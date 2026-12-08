"""Score-level sanity corrections applied after page combination."""
from __future__ import annotations

import re
from fractions import Fraction

from .mxl import Direction, Measure, parse_tempo_text


def postfix_score(measures: list[Measure]) -> list[str]:
    notes: list[str] = []
    if not measures:
        return notes
    # tempo: if missing at the start, look for "= 70"-like words anywhere in the first system
    has_tempo = any(d.kind == "tempo" for d in measures[0].directions)
    if not has_tempo:
        for m in measures[:6]:
            for d in m.directions:
                if d.kind == "words":
                    mm = re.search(r"=\s*([0-9oO°ºlI|SsBZ]{2,3})", str(d.value))
                    if mm:
                        v = parse_tempo_text(mm.group(1))
                        if v:
                            measures[0].directions.append(Direction("tempo", Fraction(0), 1, v))
                            notes.append(f"tempo from text: {v}")
                            has_tempo = True
                            break
            if has_tempo:
                break
    if not has_tempo:
        tempos = [d for m in measures for d in m.directions if d.kind == "tempo"]
        if tempos:
            measures[0].directions.append(Direction("tempo", Fraction(0), 1, tempos[0].value))
            notes.append("tempo taken from later marking")
        else:
            notes.append("no tempo found; default used")
    return notes
