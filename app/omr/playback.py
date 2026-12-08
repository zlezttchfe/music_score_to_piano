"""Turn the recognised score into a playback timeline (JSON-ready).

Handles: repeats and voltas, D.C./D.S./Fine/Coda (common forms), ties,
octave-shift lines (8va/8vb/15ma), tempo, dynamics and hairpins,
sustain pedal, staccato, grace notes and fermatas.  Also produces cursor
key-frames so the UI can show where we are on the original image.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction

from .layout import MeasureBox
from .mxl import Measure

DYN_VEL = {"pppp": 0.18, "ppp": 0.24, "pp": 0.32, "p": 0.42, "mp": 0.52, "mf": 0.62,
           "f": 0.74, "ff": 0.85, "fff": 0.93, "ffff": 1.0, "sf": 0.85, "sfz": 0.88,
           "fp": 0.74, "rfz": 0.85, "fz": 0.85}


@dataclass
class Played:
    measure: int          # index into the measure list
    start_q: Fraction     # absolute position in quarters on the played timeline
    pass_no: int          # how many times this measure has been played before


def expand_repeats(measures: list[Measure]) -> list[tuple[int, int]]:
    """Return the playing order as a list of (measure index, pass number)."""
    n = len(measures)
    words = {i: " ".join(str(d.value) for d in m.directions if d.kind == "words").lower()
             for i, m in enumerate(measures)}
    fine = next((i for i, w in words.items() if re.search(r"\bfine\b", w)), None)
    segno = next((i for i, w in words.items() if "segno" in w or "𝄋" in w), None)
    coda_targets = [i for i, w in words.items() if re.search(r"\bcoda\b", w) and "to coda" not in w]
    to_coda = next((i for i, w in words.items() if "to coda" in w), None)

    order: list[tuple[int, int]] = []
    played_count = [0] * n
    i = 0
    repeat_start = 0
    repeat_pass: dict[int, int] = {}      # backward-repeat measure -> times taken
    jumped = False                         # a D.C./D.S. jump has happened
    guard = 0
    while i < n and guard < n * 8:
        guard += 1
        m = measures[i]
        if m.repeat_forward and repeat_pass.get(("fw", i), 0) == 0:
            repeat_start = i
        # voltas: skip an ending whose numbers do not include the current pass
        if m.ending_start:
            cur_pass = repeat_pass.get(("cur", repeat_start), 0) + 1
            if cur_pass not in m.ending_start and not jumped:
                # skip to the end of this ending
                j = i
                while j < n and not (measures[j].ending_stop or measures[j].repeat_backward):
                    j += 1
                i = j + 1
                continue
        order.append((i, played_count[i]))
        played_count[i] += 1
        if jumped and fine is not None and i == fine:
            break
        if jumped and to_coda is not None and i == to_coda and coda_targets:
            tgt = next((c for c in coda_targets if c > i), None)
            if tgt is not None:
                i = tgt
                continue
        if m.repeat_backward and not jumped:
            taken = repeat_pass.get(i, 0)
            if taken < m.repeat_times - 1:
                repeat_pass[i] = taken + 1
                repeat_pass[("cur", repeat_start)] = repeat_pass.get(("cur", repeat_start), 0) + 1
                i = repeat_start
                continue
            repeat_pass[("cur", repeat_start)] = 0
            repeat_start = i + 1
        w = words.get(i, "")
        if not jumped and ("d.c." in w or "da capo" in w):
            jumped = True
            i = 0
            continue
        if not jumped and ("d.s." in w or "dal segno" in w) and segno is not None:
            jumped = True
            i = segno
            continue
        i += 1
    return order


def build_playback(measures: list[Measure], boxes: list[MeasureBox | None],
                   default_tempo: float = 90.0) -> dict:
    order = expand_repeats(measures)

    # --- tempo map (quarters -> seconds), piecewise constant -------------
    tempo_points: list[tuple[Fraction, float]] = []
    pos = Fraction(0)
    played: list[Played] = []
    initial_tempo = None
    for mi, pass_no in order:
        m = measures[mi]
        played.append(Played(mi, pos, pass_no))
        for d in m.directions:
            if d.kind == "tempo":
                if initial_tempo is None and not tempo_points:
                    initial_tempo = d.value
                tempo_points.append((pos + d.onset, float(d.value)))
        pos += measure_length(m)
    total_q = pos
    if initial_tempo is None:
        initial_tempo = default_tempo
    tempo_points = [(Fraction(0), float(initial_tempo))] + sorted(tempo_points)

    # fermatas add a pause after the note: extra quarters inserted in the time map
    fermata_extra: list[tuple[Fraction, Fraction]] = []
    for p in played:
        m = measures[p.measure]
        for n in m.notes:
            if n.fermata and not n.grace:
                fermata_extra.append((p.start_q + n.onset + n.dur, n.dur * Fraction(3, 4)))
    fermata_extra.sort()

    def q2s(q: Fraction) -> float:
        t = 0.0
        prev_q, prev_bpm = Fraction(0), tempo_points[0][1]
        for tq, bpm in tempo_points[1:]:
            if tq >= q:
                break
            t += float(tq - prev_q) * 60.0 / prev_bpm
            prev_q, prev_bpm = tq, bpm
        t += float(q - prev_q) * 60.0 / prev_bpm
        # fermata pauses
        for fq, extra in fermata_extra:
            if fq <= q:
                t += float(extra) * 60.0 / bpm_at(fq)
        return t

    def bpm_at(q: Fraction) -> float:
        b = tempo_points[0][1]
        for tq, bpm in tempo_points:
            if tq <= q:
                b = bpm
        return b

    # --- dynamics timeline ------------------------------------------------
    dyn_points: list[tuple[Fraction, float]] = [(Fraction(0), DYN_VEL["mf"])]
    wedges: list[tuple[Fraction, str]] = []
    for p in played:
        for d in measures[p.measure].directions:
            if d.kind == "dynamic" and str(d.value) in DYN_VEL:
                dyn_points.append((p.start_q + d.onset, DYN_VEL[str(d.value)]))
            elif d.kind == "wedge":
                wedges.append((p.start_q + d.onset, str(d.value)))
    dyn_points.sort()

    def velocity(q: Fraction) -> float:
        v = dyn_points[0][1]
        for dq, dv in dyn_points:
            if dq <= q:
                v = dv
        # hairpin: ramp +-0.12 across the wedge
        start = None
        for wq, typ in wedges:
            if wq > q:
                if start and typ == "stop":
                    sq, styp = start
                    frac = float((q - sq) / max(wq - sq, Fraction(1, 8)))
                    v += (0.12 if styp == "crescendo" else -0.12) * frac
                break
            start = (wq, typ) if typ in ("crescendo", "diminuendo") else None
        return max(0.1, min(1.0, v))

    # --- octave shifts (per staff, along the played timeline) ------------
    octave_spans: list[tuple[int, Fraction, Fraction, int]] = []
    active: dict[int, tuple[Fraction, int]] = {}
    for p in played:
        for d in sorted((d for d in measures[p.measure].directions if d.kind == "octave"),
                        key=lambda d: d.onset):
            typ, size = d.value
            q = p.start_q + d.onset
            semis = 12 if size == 8 else 24 if size == 15 else 36 if size == 22 else 12
            if typ == "down":          # 8va: written lower than sounding
                active[d.staff] = (q, semis)
            elif typ == "up":          # 8vb
                active[d.staff] = (q, -semis)
            elif typ == "stop" and d.staff in active:
                s, sh = active.pop(d.staff)
                octave_spans.append((d.staff, s, q, sh))
    for staff, (s, sh) in active.items():
        octave_spans.append((staff, s, total_q + 1, sh))

    def octave_shift(staff: int, q: Fraction) -> int:
        for st, s, e, sh in octave_spans:
            if st == staff and s <= q <= e:
                return sh
        return 0

    # --- pedal ------------------------------------------------------------
    pedal_events: list[tuple[Fraction, str]] = []
    for p in played:
        m = measures[p.measure]
        for d in m.directions:
            if d.kind == "pedal":
                pedal_events.append((p.start_q + d.onset, str(d.value)))
    pedal_events.sort()
    pedal_spans: list[tuple[Fraction, Fraction]] = []
    down_at = None
    for idx, (q, typ) in enumerate(pedal_events):
        if typ in ("start", "change", "resume"):
            if down_at is not None and q > down_at:
                pedal_spans.append((down_at, q))
            down_at = q
        elif typ in ("stop", "discontinue") and down_at is not None:
            pedal_spans.append((down_at, q))
            down_at = None
    if down_at is not None:
        # an unterminated "Ped." lasts until the end of its measure
        end = next((p.start_q + measure_length(measures[p.measure]) for p in played
                    if p.start_q <= down_at < p.start_q + measure_length(measures[p.measure])), total_q)
        pedal_spans.append((down_at, end))
    # a "Ped." that is followed much later by the next one: cap to 1 measure
    capped = []
    for s, e in pedal_spans:
        mlen = next((measure_length(measures[p.measure]) for p in played
                     if p.start_q <= s < p.start_q + measure_length(measures[p.measure])), Fraction(4))
        capped.append((s, min(e, s + mlen + Fraction(1, 2))))
    pedal_spans = capped

    def pedal_release(q_end: Fraction) -> Fraction:
        for s, e in pedal_spans:
            if s <= q_end < e:
                return e
        return q_end

    # --- notes ------------------------------------------------------------
    notes_out: list[dict] = []
    cursor: list[dict] = []
    open_ties: dict[tuple[int, int], dict] = {}     # (staff, midi) -> note dict
    for pi, p in enumerate(played):
        m = measures[p.measure]
        box = boxes[p.measure] if p.measure < len(boxes) else None
        onsets: dict[Fraction, list[float]] = {}
        grace_buf: dict[tuple[int, Fraction], list] = {}
        for n in sorted(m.notes, key=lambda n: (n.onset, not n.grace)):
            q0 = p.start_q + n.onset
            if box is not None:
                if n.img_x is not None and (box.left - 18) <= n.img_x <= (box.right + 18):
                    onsets.setdefault(n.onset, []).append(float(n.img_x))
                elif n.x is not None and m.width:
                    px = box.left + n.x * (box.right - box.left) / m.width
                    onsets.setdefault(n.onset, []).append(px)
                elif not n.grace:
                    frac = float(n.onset) / max(float(measure_length(m)), 0.25)
                    onsets.setdefault(n.onset, []).append(box.left + (0.08 + 0.84 * min(1.0, frac)) * (box.right - box.left))
            elif not n.grace:
                onsets.setdefault(n.onset, [])
            if n.rest or n.midi is None:
                continue
            midi = n.midi + octave_shift(n.staff, q0)
            if n.grace:
                grace_buf.setdefault((n.staff, n.onset), []).append(midi)
                continue
            key = (n.staff, midi)
            if n.tie_stop and key in open_ties:
                prev = open_ties[key]
                if abs(prev["_qend"] - q0) <= Fraction(1, 64):
                    prev["_qend"] = q0 + n.dur
                    if not n.tie_start:
                        open_ties.pop(key)
                    continue
            dur_q = n.dur * (Fraction(1, 2) if n.staccato else 1)
            nd = {"_q0": q0, "_qend": q0 + dur_q, "m": midi, "h": n.staff,
                  "v": round(velocity(q0) * (1.08 if n.staff == 1 else 0.95), 3),
                  "mi": p.measure, "pi": pi}
            notes_out.append(nd)
            if n.tie_start:
                open_ties[key] = nd
        # grace notes: short notes right before their principal note
        for (staff, on), midis in grace_buf.items():
            q0 = p.start_q + on
            t0 = q2s(q0)
            k = len(midis)
            for gi, gm in enumerate(midis):
                notes_out.append({"_t": max(0.0, t0 - 0.07 * (k - gi)), "_d": 0.09,
                                  "m": gm, "h": staff, "v": round(velocity(q0) * 0.9, 3),
                                  "mi": p.measure, "pi": pi, "g": 1})
        # cursor key-frames
        if box is not None:
            for on in sorted(onsets):
                xs = onsets[on]
                if not xs:
                    continue
                cursor.append({"t": round(q2s(p.start_q + on), 4), "x": round(min(xs), 1),
                               "pg": m.page, "top": round(box.top, 1), "bot": round(box.bottom, 1),
                               "mi": p.measure, "pi": pi})
            # end-of-measure key frame for smooth movement
            cursor.append({"t": round(q2s(p.start_q + measure_length(m)) - 0.001, 4),
                           "x": round(box.right - 4, 1), "pg": m.page, "top": round(box.top, 1),
                           "bot": round(box.bottom, 1), "mi": p.measure, "pi": pi, "end": 1})

    for nd in notes_out:
        if "_q0" in nd:
            q0, qend = nd.pop("_q0"), nd.pop("_qend")
            t0 = q2s(q0)
            t_written = q2s(qend)
            t_release = q2s(pedal_release(qend))
            nd["t"] = round(t0, 4)
            nd["d"] = round(max(0.05, t_written - t0), 4)          # key held
            nd["s"] = round(max(0.05, t_release - t0), 4)          # sounding (with pedal)
        else:
            nd["t"] = round(nd.pop("_t"), 4)
            nd["d"] = nd["s"] = nd.pop("_d")
    notes_out.sort(key=lambda d: (d["t"], d["m"]))

    measures_out = []
    first_time: dict[int, float] = {}
    for pi, p in enumerate(played):
        first_time.setdefault(p.measure, q2s(p.start_q))
    for i, m in enumerate(measures):
        b = boxes[i] if i < len(boxes) else None
        measures_out.append({
            "i": i, "n": m.number, "pg": m.page, "flags": m.flags, "src": m.source,
            "box": [round(b.left, 1), round(b.top, 1), round(b.right, 1), round(b.bottom, 1)] if b else None,
            "t": round(first_time.get(i, 0.0), 4),
        })
    played_out = [{"mi": p.measure, "t": round(q2s(p.start_q), 4),
                   "t1": round(q2s(p.start_q + measure_length(measures[p.measure])), 4)} for p in played]
    return {
        "notes": notes_out,
        "cursor": cursor,
        "measures": measures_out,
        "played": played_out,
        "pedal": [[round(q2s(s), 4), round(q2s(e), 4)] for s, e in pedal_spans],
        "tempo": float(initial_tempo),
        "duration": round(q2s(total_q), 4),
    }


def measure_length(m: Measure) -> Fraction:
    lengths = m.voice_lengths()
    if not lengths:
        return m.nominal
    L = max(lengths.values())
    # pickup / short measures keep their real length; overfull ones are clamped
    return L if L < m.nominal else m.nominal
