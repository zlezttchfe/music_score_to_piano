"""Rhythm validation and automatic repair of recognised measures.

A measure is *valid* when every voice of every staff fills exactly the
measure length given by the time signature (pickup measures excepted).
Typical OMR mistakes that break this rule, and that we try to undo:

* fingering digits ("3", "5"...) read as tuplet numbers
* augmentation dots missed or invented
* voices split / shuffled by wrong time-slot alignment
"""
from __future__ import annotations

import copy
import itertools
from fractions import Fraction

from .mxl import Measure, Note, TYPE_Q


def type_duration(n: Note, with_tuplet: bool = True) -> Fraction | None:
    base = TYPE_Q.get(n.type)
    if base is None:
        return None
    d = base * (2 - Fraction(1, 2 ** n.dots))
    if with_tuplet and n.tuplet:
        a, b = n.tuplet
        if a and b:
            d = d * b / a
    return d


def voice_groups(m: Measure, staff: int | None = None) -> dict[tuple[int, str], list[list[Note]]]:
    """Return chord groups per (staff, voice), each ordered in time."""
    out: dict[tuple[int, str], list[list[Note]]] = {}
    for n in m.notes:
        if n.grace or (staff is not None and n.staff != staff):
            continue
        out.setdefault((n.staff, n.voice), [])
    for key in out:
        notes = [n for n in m.notes if not n.grace and (n.staff, n.voice) == key]
        groups: dict = {}
        for n in notes:
            groups.setdefault(n.onset, []).append(n)
        out[key] = [groups[k] for k in sorted(groups)]
    return out


def measure_status(m: Measure, allow_short: bool = False) -> tuple[bool, list[str]]:
    issues = []
    lengths = m.voice_lengths()
    nominal = m.nominal
    if not lengths:
        return False, ["empty"]
    staves = {k[0] for k in lengths}
    for k, L in lengths.items():
        if L != nominal:
            if allow_short and L < nominal and len(set(lengths.values())) == 1:
                continue
            issues.append(f"staff{k[0]}v{k[1]}:{L}!={nominal}")
    for s in (1, 2):
        if s not in staves:
            issues.append(f"staff{s}:empty")
    return not issues, issues


def _resequence_voice(groups: list[list[Note]], start: Fraction):
    t = start
    for g in groups:
        for n in g:
            n.onset = t
        t += g[0].dur


def _recompute(m: Measure, staff: int, mode: str) -> None:
    """Re-lay notes of a staff sequentially from their durations.

    mode 'voices': keep Audiveris voices, re-sequence each one.
    mode 'single': merge all voices of the staff into one stream ordered by x.
    """
    if mode == "voices":
        for (s, v), groups in voice_groups(m, staff).items():
            start = groups[0][0].onset if groups else Fraction(0)
            # a voice starting at a non-zero offset keeps its offset only if it
            # is a secondary voice; the first voice always starts at 0
            _resequence_voice(groups, start)
    else:
        notes = [n for n in m.notes if n.staff == staff and not n.grace]
        if not notes or any(n.x is None for n in notes):
            return
        notes.sort(key=lambda n: n.x)
        groups: list[list[Note]] = []
        for n in notes:
            if groups and abs(groups[-1][0].x - n.x) <= 6 and groups[-1][0].dur == n.dur:
                groups[-1].append(n)
            else:
                groups.append([n])
        v = notes[0].voice
        for g in groups:
            for n in g:
                n.voice = v
        _resequence_voice(groups, Fraction(0))


def _apply_durations(m: Measure, staff: int, strip_tuplets: bool):
    for n in m.notes:
        if n.staff != staff or n.grace or n.measure_rest:
            continue
        if strip_tuplets and n.tuplet:
            n.tuplet = None
        d = type_duration(n)
        if d is not None:
            n.dur = d


def _staff_valid(m: Measure, staff: int, allow_short: bool) -> bool:
    lengths = {k: v for k, v in m.voice_lengths().items() if k[0] == staff}
    if not lengths:
        return False
    if all(L == m.nominal for L in lengths.values()):
        return True
    return allow_short and len(set(lengths.values())) == 1 and next(iter(lengths.values())) < m.nominal


def repair_measure(m: Measure, allow_short: bool = False) -> tuple[Measure, list[str]]:
    """Try to make every staff of the measure rhythmically valid.

    Returns the (possibly modified copy of the) measure and a list of the
    repairs that were applied.  Measures that cannot be repaired get the
    flag 'rhythm' so the UI can mark them.
    """
    m = copy.deepcopy(m)
    applied: list[str] = []
    for staff in (1, 2):
        if not any(n.staff == staff for n in m.notes):
            continue
        if _staff_valid(m, staff, allow_short):
            continue
        base = copy.deepcopy(m.notes)
        fixed = False
        attempts = [
            ("retime", False, "voices"),
            ("strip-tuplets", True, "voices"),
            ("single-voice", False, "single"),
            ("strip-tuplets+single-voice", True, "single"),
        ]
        for name, strip, mode in attempts:
            m.notes = copy.deepcopy(base)
            _apply_durations(m, staff, strip)
            _recompute(m, staff, mode)
            if _staff_valid(m, staff, allow_short):
                applied.append(f"S{staff}:{name}")
                fixed = True
                break
        if not fixed:
            # try fixing missed beam: two notes with dur=1 whose onsets are 1/2 apart
            trial = copy.deepcopy(base)
            s_notes = [n for n in trial if n.staff == staff and not n.grace]
            if s_notes:
                # group by (onset, voice) or x
                by_x = sorted(s_notes, key=lambda n: (n.onset, n.x if n.x is not None else 0.0))
                changed = False
                for idx_a in range(len(by_x) - 1):
                    a, b = by_x[idx_a], by_x[idx_a + 1]
                    if a.dur == Fraction(1) and b.dur == Fraction(1) and (b.onset - a.onset) == Fraction(1, 2):
                        a.type = "eighth"
                        a.dur = Fraction(1, 2)
                        b.type = "eighth"
                        b.dur = Fraction(1, 2)
                        changed = True
                if changed:
                    m.notes = trial
                    _recompute(m, staff, "single")
                    if _staff_valid(m, staff, allow_short):
                        applied.append(f"S{staff}:missed-beam")
                        fixed = True
        if not fixed:
            # try toggling a single augmentation dot
            for strip, mode in itertools.product((False, True), ("voices", "single")):
                cands = [i for i, n in enumerate(base) if n.staff == staff and not n.grace
                         and not n.rest and not n.chord and n.type in TYPE_Q]
                for i, delta in itertools.product(cands, (1, -1)):
                    trial = copy.deepcopy(base)
                    tn = trial[i]
                    if tn.dots + delta < 0 or tn.dots + delta > 2:
                        continue
                    tn.dots += delta
                    # chord partners share the dot
                    for o in trial:
                        if o is not tn and o.staff == staff and o.onset == tn.onset and o.voice == tn.voice:
                            o.dots = tn.dots
                    m.notes = trial
                    _apply_durations(m, staff, strip)
                    _recompute(m, staff, mode)
                    if _staff_valid(m, staff, allow_short):
                        applied.append(f"S{staff}:dot{'+' if delta > 0 else '-'}@{tn.name()}"
                                       + ("+strip" if strip else "") + ("+single" if mode == "single" else ""))
                        fixed = True
                        break
                if fixed:
                    break
        if not fixed:
            m.notes = base
            if "rhythm" not in m.flags:
                m.flags.append("rhythm")
    return m, applied
