"""Dual-engine ensemble: combine Audiveris (multi-scale) + homr (UNet+Transformer).

For every measure and each hand (staff 1 = RH, staff 2 = LH) independently:
  1. Repair and select the best Audiveris candidate across scales.
  2. Align homr's measures on the same page (exact or Needleman-Wunsch DP).
  3. Cross-check Audiveris vs homr:
       - Both valid & identical -> 'consensus' (highest confidence, no flags!)
       - Only one valid         -> pick the valid engine, flag for optional AI check
       - Both valid & differ    -> pick preferred engine (default: homr when key matches),
                                   flag 'homr-diff' so AI reviewer can adjudicate
       - Neither valid          -> pick best non-empty candidate, flag 'rhythm'
"""
from __future__ import annotations

import copy
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .layout import MeasureBox, read_layout
from .mxl import Measure, Note, Score, parse_score
from .repair import measure_status, repair_measure


@dataclass
class VariantResult:
    name: str
    scale: float
    score: Score
    layout: list[MeasureBox]
    engine: str = "audiveris"          # "audiveris" | "homr"


@dataclass
class PageResult:
    measures: list[Measure]
    boxes: list[MeasureBox | None]     # in original image pixels
    report: list[dict] = field(default_factory=list)
    homr_notes: dict[int, str] = field(default_factory=dict)  # page-local mi -> compact text
    dual_candidates: dict[int, dict] = field(default_factory=dict)  # page-local mi -> {aud: [Note], homr: [Note]}


def load_variant(name: str, scale: float, mxl: Path, omr: Path | None, page: int,
                 default_time: tuple[int, int] = (4, 4),
                 engine: str = "audiveris") -> VariantResult | None:
    try:
        score = parse_score(mxl, page=page, default_time=default_time)
    except Exception:
        return None
    layout = read_layout(omr) if omr else []
    return VariantResult(name, scale, score, layout, engine=engine)


def staff_signature(m: Measure, staff: int) -> Counter:
    c = Counter()
    for n in m.notes:
        if n.staff != staff:
            continue
        if n.grace:
            c[("g", n.midi)] += 1
            continue
        c[(n.onset, "R" if n.rest else n.midi, n.dur)] += 1
    return c


def measure_signature(m: Measure) -> Counter:
    c = Counter()
    for n in m.notes:
        if n.grace:
            continue
        c[(n.staff, n.onset, "R" if n.rest else n.midi, n.dur)] += 1
    return c


def similarity(a: Counter, b: Counter) -> float:
    inter = sum((a & b).values())
    tot = sum(a.values()) + sum(b.values())
    return 1.0 if tot == 0 else 2 * inter / tot


def _scaled_box(b: MeasureBox, scale: float) -> MeasureBox:
    f = 1.0 / scale
    return MeasureBox(system=b.system, left=b.left * f, right=b.right * f,
                      top=b.top * f, bottom=b.bottom * f,
                      staff_tops=[y * f for y in b.staff_tops],
                      staff_bottoms=[y * f for y in b.staff_bottoms])


def _staff_valid(m: Measure, staff: int, allow_short: bool) -> bool:
    lengths = {k: v for k, v in m.voice_lengths().items() if k[0] == staff}
    if not lengths:
        return False
    # Also verify each voice has no internal time gaps (e.g. broken triplets)
    for (s, v), L in lengths.items():
        if L != m.nominal and not (allow_short and len(set(lengths.values())) == 1 and L < m.nominal):
            return False
        groups: dict = {}
        for n in m.notes:
            if not n.grace and n.staff == s and n.voice == v:
                groups.setdefault(n.onset, n.dur)
        t = None
        for on in sorted(groups):
            if t is not None and on > t:
                return False
            t = max(t, on + groups[on]) if t is not None else on + groups[on]
    return True


def _align_homr_measures(aud_ref: list[Measure], homr_ms: list[Measure]) -> list[Measure | None]:
    """Align homr measures to Audiveris measure indices using Needleman-Wunsch DP."""
    n, k = len(aud_ref), len(homr_ms)
    if k == 0:
        return [None] * n
    if k == n:
        return list(homr_ms)
    if abs(k - n) > max(6, n // 2):
        return [None] * n

    aud_sigs = [measure_signature(m) for m in aud_ref]
    homr_sigs = [measure_signature(m) for m in homr_ms]
    gap = -0.15

    dp = [[0.0] * (k + 1) for _ in range(n + 1)]
    bt = [[0] * (k + 1) for _ in range(n + 1)]  # 1=diag, 2=up(skip aud), 3=left(skip homr)
    for i in range(1, n + 1):
        dp[i][0] = i * gap
        bt[i][0] = 2
    for j in range(1, k + 1):
        dp[0][j] = j * gap
        bt[0][j] = 3

    for i in range(1, n + 1):
        for j in range(1, k + 1):
            sim = similarity(aud_sigs[i - 1], homr_sigs[j - 1])
            d = dp[i - 1][j - 1] + sim
            u = dp[i - 1][j] + gap
            l = dp[i][j - 1] + gap
            if d >= u and d >= l:
                dp[i][j] = d
                bt[i][j] = 1
            elif u >= l:
                dp[i][j] = u
                bt[i][j] = 2
            else:
                dp[i][j] = l
                bt[i][j] = 3

    aligned: list[Measure | None] = [None] * n
    i, j = n, k
    while i > 0 or j > 0:
        move = bt[i][j]
        if move == 1:
            sim = similarity(aud_sigs[i - 1], homr_sigs[j - 1])
            if sim >= 0.25:
                aligned[i - 1] = homr_ms[j - 1]
            i -= 1
            j -= 1
        elif move == 2:
            i -= 1
        else:
            j -= 1
    return aligned


def _format_compact(m: Measure) -> str:
    parts = []
    for staff in (1, 2):
        hand = "RH(S1)" if staff == 1 else "LH(S2)"
        groups: dict = {}
        for n in m.notes:
            if n.staff == staff and not n.grace:
                groups.setdefault((n.onset, n.voice), []).append(n)
        if not groups:
            parts.append(f"  {hand}: EMPTY")
            continue
        toks = []
        for (on, v), ns in sorted(groups.items()):
            p = "+".join(x.name() for x in ns)
            t = "~" if any(x.tie_start for x in ns) else ""
            toks.append(f"{p}({ns[0].dur}){t}@{on}[v{v}]")
        parts.append(f"  {hand}: " + ", ".join(toks))
    return "\n".join(parts)


def _vote_directions(chosen: Measure, all_versions: list[Measure]) -> None:
    need = len(all_versions) / 2
    for kind in ("tempo", "octave", "dynamic", "pedal"):
        votes: Counter = Counter()
        examples = {}
        for mv in all_versions:
            seen = set()
            for d in mv.directions:
                if d.kind != kind:
                    continue
                key = (d.staff, str(d.value), round(float(d.onset) * 2) / 2)
                if key in seen:
                    continue
                seen.add(key)
                votes[key] += 1
                examples.setdefault(key, d)
        have = {(d.staff, str(d.value), round(float(d.onset) * 2) / 2)
                for d in chosen.directions if d.kind == kind}
        if kind == "tempo":
            if votes and not have:
                best_key = votes.most_common(1)[0][0]
                chosen.directions.append(examples[best_key])
            continue
        for key, cnt in votes.items():
            if key not in have and cnt > need:
                chosen.directions.append(examples[key])
        if len(all_versions) >= 3:
            chosen.directions = [d for d in chosen.directions if d.kind != kind or
                                 votes[(d.staff, str(d.value), round(float(d.onset) * 2) / 2)] >= 2]
    if not any(d.kind == "tempo" for d in chosen.directions):
        for mv in all_versions:
            for d in mv.directions:
                if d.kind == "words" and "=" in str(d.value):
                    if not any(x.kind == "words" and x.value == d.value for x in chosen.directions):
                        chosen.directions.append(d)


def combine_page(
    variants: list[VariantResult],
    is_first_page: bool,
    is_last_page: bool,
    homr_variant: VariantResult | None = None,
    prefer_homr_on_tie: bool = True,
) -> PageResult:
    variants = [v for v in variants if v and v.score.measures]
    if not variants and homr_variant and homr_variant.score.measures:
        # Pure homr fallback if Audiveris completely failed on this page
        variants = [homr_variant]
        homr_variant = None
    if not variants:
        return PageResult([], [], [{"error": "no recognition result"}])

    counts = Counter(len(v.score.measures) for v in variants)
    best_count = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    usable = [v for v in variants if len(v.score.measures) == best_count]

    # Align homr measures to the Audiveris page grid
    homr_aligned: list[Measure | None] = [None] * best_count
    if homr_variant and homr_variant.score.measures:
        homr_aligned = _align_homr_measures(usable[0].score.measures, homr_variant.score.measures)

    measures: list[Measure] = []
    boxes: list[MeasureBox | None] = []
    report = []
    homr_notes: dict[int, str] = {}
    dual_candidates: dict[int, dict] = {}
    n_meas = best_count

    for i in range(n_meas):
        allow_short = (i == 0 and is_first_page) or (i == n_meas - 1 and is_last_page)
        cands = []
        for v in usable:
            raw = v.score.measures[i]
            fixed, applied = repair_measure(raw, allow_short=allow_short)
            cands.append((v, fixed, applied))

        key_vote = Counter((c[1].fifths, c[1].beats, c[1].beat_type) for c in cands)
        maj_key = key_vote.most_common(1)[0][0]

        hm_raw = homr_aligned[i]
        hm_fixed: Measure | None = None
        if hm_raw is not None:
            # Ensure homr uses the page's nominal time signature if it lacked an explicit one
            hm_copy = copy.deepcopy(hm_raw)
            if not hm_copy.has_explicit_time:
                hm_copy.beats, hm_copy.beat_type = maj_key[1], maj_key[2]
            hm_fixed, _ = repair_measure(hm_copy, allow_short=allow_short)
            homr_notes[i] = _format_compact(hm_fixed)

        chosen_notes_by_staff: dict[int, list[Note]] = {}
        aud_notes_by_staff: dict[int, list[Note]] = {}
        staff_sources: dict[int, str] = {}
        staff_consensus: dict[int, bool] = {}
        aud_exact: dict[int, int] = {}
        base_idx_s1 = 0

        for staff in (1, 2):
            sigs = [staff_signature(c[1], staff) for c in cands]

            def staff_score(idx):
                v, m, applied = cands[idx]
                sig = sigs[idx]
                has_notes = len(sig) > 0
                ok = _staff_valid(m, staff, allow_short)
                key_ok = (m.fifths, m.beats, m.beat_type) == maj_key
                agree = sum(similarity(sig, sigs[j]) for j in range(len(cands)) if j != idx)
                s_repairs = sum(1 for a in applied if a.startswith(f"S{staff}:"))
                return (ok, has_notes, key_ok, round(agree, 6), -s_repairs)

            best_idx = max(range(len(cands)), key=staff_score)
            if staff == 1:
                base_idx_s1 = best_idx
            aud_m = cands[best_idx][1]
            aud_notes_by_staff[staff] = [copy.deepcopy(n) for n in aud_m.notes if n.staff == staff]
            aud_sig = sigs[best_idx]
            aud_ok = _staff_valid(aud_m, staff, allow_short)
            aud_has = len(aud_sig) > 0
            aud_exact[staff] = sum(
                1 for j in range(len(cands)) if j != best_idx and similarity(aud_sig, sigs[j]) == 1.0
            )

            # Compare Audiveris winner vs homr
            use_homr = False
            consensus = False
            if hm_fixed is not None:
                hm_sig = staff_signature(hm_fixed, staff)
                hm_ok = _staff_valid(hm_fixed, staff, allow_short)
                hm_has = len(hm_sig) > 0
                sim_ah = similarity(aud_sig, hm_sig)

                if sim_ah == 1.0 and aud_ok and hm_ok:
                    consensus = True
                    use_homr = False
                elif hm_ok and not aud_ok:
                    use_homr = True
                elif aud_ok and not hm_ok:
                    use_homr = False
                elif hm_ok and aud_ok:
                    # Both rhythm-valid but differ!
                    hm_key_ok = (hm_fixed.fifths == maj_key[0])
                    hm_tup = any(n.tuplet for n in hm_fixed.notes if n.staff == staff)
                    aud_tup = any(n.tuplet for n in aud_m.notes if n.staff == staff)
                    if hm_tup and not aud_tup:
                        use_homr = False
                    elif aud_tup and not hm_tup and hm_key_ok:
                        use_homr = True
                    elif hm_key_ok and (prefer_homr_on_tie or aud_exact[staff] < len(cands) - 1):
                        use_homr = True
                elif hm_has and not aud_has:
                    use_homr = True

            if use_homr and hm_fixed is not None:
                chosen_notes_by_staff[staff] = [copy.deepcopy(n) for n in hm_fixed.notes if n.staff == staff]
                staff_sources[staff] = "homr"
            else:
                chosen_notes_by_staff[staff] = [copy.deepcopy(n) for n in aud_m.notes if n.staff == staff]
                staff_sources[staff] = "consensus" if consensus else "audiveris"
            staff_consensus[staff] = consensus

        base_v, base_m, _ = cands[base_idx_s1]
        merged = copy.deepcopy(base_m)
        merged.notes = []
        for staff in (1, 2):
            win_notes = chosen_notes_by_staff[staff]
            if staff == 2 and staff_sources[2] != "homr":
                # Rescale default-x from staff 2's Audiveris winner if width differs
                s2_m = cands[max(range(len(cands)), key=lambda idx: (
                    _staff_valid(cands[idx][1], 2, allow_short),
                    len(staff_signature(cands[idx][1], 2)) > 0,
                ))][1]
                if s2_m.width and merged.width:
                    for nn in win_notes:
                        if nn.x is not None:
                            nn.x = nn.x * merged.width / s2_m.width
            merged.notes.extend(win_notes)

        _vote_directions(merged, [c[1] for c in cands])

        valid, issues = measure_status(merged, allow_short=allow_short)
        merged.flags = []
        if not valid:
            merged.flags.append("rhythm")
        if hm_fixed is not None:
            if staff_consensus[1] and staff_consensus[2]:
                merged.source = "consensus"
            else:
                merged.source = "homr" if ("homr" in staff_sources.values()) else "audiveris"
                if not (staff_consensus[1] and staff_consensus[2]):
                    merged.flags.append("homr-diff")
        else:
            merged.source = "audiveris"
            others = len(cands) - 1
            if others >= 1 and (aud_exact[1] == 0 or aud_exact[2] == 0):
                merged.flags.append("disagree")
        if "staff1:empty" in issues or "staff2:empty" in issues:
            merged.flags.append("empty-staff")

        if hm_fixed is not None and not (staff_consensus[1] and staff_consensus[2]):
            dual_candidates[i] = {
                "aud": aud_notes_by_staff[1] + aud_notes_by_staff[2],
                "homr": [copy.deepcopy(n) for n in hm_fixed.notes],
            }

        measures.append(merged)
        box = base_v.layout[i] if i < len(base_v.layout) else None
        boxes.append(_scaled_box(box, base_v.scale) if box else None)
        report.append({
            "measure": i,
            "src": merged.source,
            "s1": staff_sources[1],
            "s2": staff_sources[2],
            "valid": valid,
            "flags": list(merged.flags),
        })
    return PageResult(measures, boxes, report, homr_notes, dual_candidates)
