"""MusicXML (as exported by Audiveris) -> internal score model.

The model keeps everything we need for playback and validation:
measures with exact (Fraction) timing, notes per staff/voice, ties,
grace notes, directions (tempo, dynamics, pedal, octave shift) and
repeat structure.
"""
from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
import xml.etree.ElementTree as ET

STEP_SEMI = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
TYPE_Q = {  # note type -> length in quarter notes
    "maxima": Fraction(32), "long": Fraction(16), "breve": Fraction(8),
    "whole": Fraction(4), "half": Fraction(2), "quarter": Fraction(1),
    "eighth": Fraction(1, 2), "16th": Fraction(1, 4), "32nd": Fraction(1, 8),
    "64th": Fraction(1, 16), "128th": Fraction(1, 32),
}


@dataclass
class Note:
    staff: int
    voice: str
    onset: Fraction            # quarters from measure start
    dur: Fraction              # quarters (0 for grace)
    midi: int | None           # None for rests (written pitch, before ottava)
    step: str = ""
    alter: int = 0
    octave: int = 0
    rest: bool = False
    chord: bool = False
    grace: bool = False
    tie_start: bool = False
    tie_stop: bool = False
    staccato: bool = False
    fermata: bool = False
    type: str = ""
    dots: int = 0
    tuplet: tuple[int, int] | None = None
    x: float | None = None     # default-x (tenths, measure relative)
    img_x: float | None = None # exact original-image pixel x (from homr imgpos)
    measure_rest: bool = False

    def name(self) -> str:
        if self.rest:
            return "R"
        acc = {1: "#", -1: "b", 2: "##", -2: "bb"}.get(self.alter, "")
        return f"{self.step}{acc}{self.octave}"


@dataclass
class Direction:
    kind: str                  # tempo|dynamic|pedal|octave|words|wedge
    onset: Fraction
    staff: int
    value: object = None


@dataclass
class Measure:
    index: int                 # 0-based position in the score
    number: str
    page: int                  # 0-based page (image) index
    beats: int = 4
    beat_type: int = 4
    fifths: int = 0
    clefs: dict = field(default_factory=dict)
    notes: list[Note] = field(default_factory=list)
    directions: list[Direction] = field(default_factory=list)
    repeat_forward: bool = False
    repeat_backward: bool = False
    repeat_times: int = 2
    ending_start: list[int] | None = None   # ending numbers starting here
    ending_stop: bool = False
    new_system: bool = False
    implicit: bool = False
    has_explicit_time: bool = False
    width: float | None = None             # tenths
    flags: list[str] = field(default_factory=list)
    source: str = ""                       # consensus | homr | audiveris | ai-fixed | ai-ok | import

    @property
    def nominal(self) -> Fraction:
        return Fraction(self.beats * 4, self.beat_type)

    def voice_lengths(self) -> dict[tuple[int, str], Fraction]:
        out: dict[tuple[int, str], Fraction] = {}
        for n in self.notes:
            if n.grace:
                continue
            k = (n.staff, n.voice)
            out[k] = max(out.get(k, Fraction(0)), n.onset + n.dur)
        return out


@dataclass
class Score:
    measures: list[Measure] = field(default_factory=list)
    title: str = ""


def read_musicxml_text(path: Path) -> str:
    path = Path(path)
    if path.suffix.lower() == ".mxl":
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist()
                     if not n.startswith("META-INF") and n.endswith(".xml")]
            return z.read(names[0]).decode("utf-8")
    return path.read_text(encoding="utf-8")


def _int(text, default=0):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return default


def parse_tempo_text(text: str | None) -> float | None:
    """Audiveris OCR often reads 70 as '7o' or 100 as 'l°°'. Repair it."""
    if not text:
        return None
    t = text.strip().translate(str.maketrans({"o": "0", "O": "0", "°": "0", "º": "0",
                                               "l": "1", "I": "1", "|": "1", "S": "5",
                                               "s": "5", "B": "8", "Z": "2"}))
    m = re.search(r"\d+(?:\.\d+)?", t)
    if not m:
        return None
    v = float(m.group())
    return v if 20 <= v <= 300 else None


def parse_score(path_or_text, page: int = 0, start_index: int = 0,
                default_time: tuple[int, int] = (4, 4)) -> Score:
    text = path_or_text
    if not (isinstance(path_or_text, str) and path_or_text.lstrip().startswith("<")):
        text = read_musicxml_text(Path(path_or_text))
    # Preserve homr's <!-- imgpos: X, Y --> comments as an attribute on <note> before ET strips comments
    if "imgpos:" in text:
        text = re.sub(
            r"<note([^>]*)>((?:(?!</note>).)*?)<!--\s*imgpos:\s*(\d+)\s*,\s*(\d+)\s*-->",
            r'<note\1 img-x="\3">\2',
            text,
            flags=re.S,
        )
    root = ET.fromstring(text)
    score = Score()
    t = root.find("work/work-title")
    if t is not None and t.text:
        score.title = t.text
    part = root.find("part")
    if part is None:
        return score

    divisions = 1
    beats, beat_type = default_time
    fifths = 0
    clefs: dict[int, tuple[str, int]] = {1: ("G", 2), 2: ("F", 4)}

    for mi, mel in enumerate(part.findall("measure")):
        m = Measure(index=start_index + mi, number=mel.get("number", str(mi + 1)),
                    page=page, implicit=mel.get("implicit") == "yes")
        try:
            m.width = float(mel.get("width")) if mel.get("width") else None
        except ValueError:
            m.width = None
        pos = Fraction(0)
        last_onset = Fraction(0)
        for el in mel:
            tag = el.tag
            if tag == "print":
                if el.get("new-system") == "yes" or el.get("new-page") == "yes":
                    m.new_system = True
            elif tag == "attributes":
                d = el.find("divisions")
                if d is not None:
                    divisions = _int(d.text, 1) or 1
                tm = el.find("time")
                if tm is not None and tm.find("beats") is not None:
                    beats = _int(tm.findtext("beats"), 4) or 4
                    beat_type = _int(tm.findtext("beat-type"), 4) or 4
                    m.has_explicit_time = True
                k = el.find("key/fifths")
                if k is not None:
                    fifths = _int(k.text)
                for c in el.findall("clef"):
                    num = _int(c.get("number"), 1) or 1
                    clefs[num] = (c.findtext("sign", "G"), _int(c.findtext("line"), 2))
            elif tag == "backup":
                pos -= Fraction(_int(el.findtext("duration")), divisions)
            elif tag == "forward":
                pos += Fraction(_int(el.findtext("duration")), divisions)
            elif tag == "direction":
                _parse_direction(el, m, pos, divisions)
            elif tag == "barline":
                rep = el.find("repeat")
                if rep is not None:
                    if rep.get("direction") == "forward":
                        m.repeat_forward = True
                    else:
                        m.repeat_backward = True
                        m.repeat_times = _int(rep.get("times"), 2) or 2
                end = el.find("ending")
                if end is not None:
                    nums = [int(x) for x in re.findall(r"\d+", end.get("number", ""))]
                    if end.get("type") == "start":
                        m.ending_start = nums or [1]
                    elif end.get("type") in ("stop", "discontinue"):
                        m.ending_stop = True
            elif tag == "note":
                n = _parse_note(el, divisions)
                if n.chord:
                    n.onset = last_onset
                else:
                    n.onset = pos
                    last_onset = pos
                    pos += n.dur
                m.notes.append(n)
        m.beats, m.beat_type, m.fifths = beats, beat_type, fifths
        m.clefs = dict(clefs)
        # whole-measure rests get the measure length
        for n in m.notes:
            if n.measure_rest:
                n.dur = m.nominal
        # deduplicate identical simultaneous pitches in the same staff/voice
        seen_pitches = set()
        deduped = []
        for n in m.notes:
            if not n.rest and not n.grace and n.midi is not None:
                pk = (n.staff, n.voice, n.onset, n.midi)
                if pk in seen_pitches:
                    continue
                seen_pitches.add(pk)
            deduped.append(n)
        m.notes = deduped
        score.measures.append(m)
    return score


def _parse_note(el, divisions) -> Note:
    staff = _int(el.findtext("staff"), 1) or 1
    voice = el.findtext("voice", "1")
    grace = el.find("grace") is not None
    dur = Fraction(_int(el.findtext("duration")), divisions) if not grace else Fraction(0)
    n = Note(staff=staff, voice=voice, onset=Fraction(0), dur=dur, midi=None,
             grace=grace, chord=el.find("chord") is not None,
             type=el.findtext("type", ""), dots=len(el.findall("dot")))
    dx = el.get("default-x")
    n.x = float(dx) if dx else None
    ix = el.get("img-x")
    n.img_x = float(ix) if ix else None
    r = el.find("rest")
    if r is not None:
        n.rest = True
        n.measure_rest = r.get("measure") == "yes"
    else:
        p = el.find("pitch")
        if p is not None:
            n.step = p.findtext("step", "C")
            n.alter = int(round(float(p.findtext("alter", "0"))))
            n.octave = _int(p.findtext("octave"), 4)
            n.midi = 12 * (n.octave + 1) + STEP_SEMI.get(n.step, 0) + n.alter
    for tie in el.findall("tie"):
        if tie.get("type") == "start":
            n.tie_start = True
        elif tie.get("type") == "stop":
            n.tie_stop = True
    for tied in el.findall("notations/tied"):
        if tied.get("type") == "start":
            n.tie_start = True
        elif tied.get("type") == "stop":
            n.tie_stop = True
    if el.find("notations/articulations/staccato") is not None or \
            el.find("notations/articulations/staccatissimo") is not None:
        n.staccato = True
    if el.find("notations/fermata") is not None:
        n.fermata = True
    tm = el.find("time-modification")
    if tm is not None:
        n.tuplet = (_int(tm.findtext("actual-notes"), 1), _int(tm.findtext("normal-notes"), 1))
    return n


DYN_LEVELS = ["pppp", "ppp", "pp", "p", "mp", "mf", "f", "ff", "fff", "ffff", "sf", "sfz", "fp"]


def _parse_direction(el, m: Measure, pos: Fraction, divisions: int):
    staff = _int(el.findtext("staff"), 1) or 1
    off = el.find("offset")
    onset = pos + (Fraction(_int(off.text), divisions) if off is not None else 0)
    snd = el.find("sound")
    for dt in el.findall("direction-type"):
        for c in dt:
            if c.tag == "metronome":
                v = parse_tempo_text(c.findtext("per-minute"))
                unit = c.findtext("beat-unit", "quarter")
                dotted = c.find("beat-unit-dot") is not None
                if v:
                    q = TYPE_Q.get(unit, Fraction(1)) * (Fraction(3, 2) if dotted else 1)
                    m.directions.append(Direction("tempo", onset, staff, float(v * q)))
            elif c.tag == "dynamics":
                for d in c:
                    name = d.tag if d.tag != "other-dynamics" else (d.text or "")
                    m.directions.append(Direction("dynamic", onset, staff, name))
            elif c.tag == "pedal":
                m.directions.append(Direction("pedal", onset, staff, c.get("type")))
            elif c.tag == "octave-shift":
                m.directions.append(Direction("octave", onset, staff,
                                              (c.get("type"), _int(c.get("size"), 8))))
            elif c.tag == "wedge":
                m.directions.append(Direction("wedge", onset, staff, c.get("type")))
            elif c.tag == "words" and c.text:
                m.directions.append(Direction("words", onset, staff, c.text.strip()))
    if snd is not None and snd.get("tempo") and not any(d.kind == "tempo" for d in m.directions):
        try:
            v = float(snd.get("tempo"))
            if 20 <= v <= 300:
                m.directions.append(Direction("tempo", onset, staff, v))
        except ValueError:
            pass


def dump(score: Score) -> str:
    """Compact human-readable listing, one line per measure and staff."""
    lines = []
    for m in score.measures:
        head = f"m{m.index + 1:>3} (p{m.page + 1} #{m.number}) {m.beats}/{m.beat_type} k{m.fifths:+d}"
        extras = []
        if m.repeat_forward:
            extras.append("|:")
        if m.repeat_backward:
            extras.append(":|")
        if m.ending_start:
            extras.append(f"ending{m.ending_start}")
        for d in m.directions:
            if d.kind in ("tempo", "dynamic", "octave"):
                extras.append(f"{d.kind}={d.value}")
        if m.flags:
            extras.append("FLAGS:" + ",".join(m.flags))
        lines.append(head + ("  " + " ".join(extras) if extras else ""))
        for staff in sorted({n.staff for n in m.notes}):
            groups: dict[Fraction, list[Note]] = {}
            for n in m.notes:
                if n.staff == staff:
                    groups.setdefault((n.onset, n.grace, n.voice), []).append(n)
            toks = []
            for (on, gr, v), ns in sorted(groups.items(), key=lambda kv: (kv[0][0], not kv[0][1], kv[0][2])):
                names = "+".join(x.name() for x in ns)
                d = ns[0].dur
                tok = f"{'g:' if gr else ''}{names}/{_fmt(d)}@{_fmt(on)}v{v}"
                if any(x.tie_start for x in ns):
                    tok += "~"
                toks.append(tok)
            lines.append(f"     S{staff}: " + " ".join(toks))
    return "\n".join(lines)


def _fmt(f: Fraction) -> str:
    return str(f.numerator) if f.denominator == 1 else f"{f.numerator}/{f.denominator}"


def _frac_to_str(f: Fraction) -> str:
    return f"{f.numerator}/{f.denominator}"


def _str_to_frac(s: str) -> Fraction:
    return Fraction(s)


def notes_to_dict(notes: list[Note]) -> list[dict]:
    return [
        {
            "staff": n.staff, "voice": n.voice, "onset": _frac_to_str(n.onset),
            "dur": _frac_to_str(n.dur), "midi": n.midi, "step": n.step,
            "alter": n.alter, "octave": n.octave, "rest": n.rest,
            "chord": n.chord, "grace": n.grace, "tie_start": n.tie_start,
            "tie_stop": n.tie_stop, "staccato": n.staccato, "fermata": n.fermata,
            "type": n.type, "dots": n.dots, "tuplet": list(n.tuplet) if n.tuplet else None,
            "x": n.x, "img_x": n.img_x, "measure_rest": n.measure_rest,
        }
        for n in notes
    ]


def notes_from_dict(items: list[dict]) -> list[Note]:
    out = []
    for nd in items:
        out.append(Note(
            staff=nd["staff"], voice=nd["voice"],
            onset=_str_to_frac(nd["onset"]), dur=_str_to_frac(nd["dur"]),
            midi=nd["midi"], step=nd.get("step", ""), alter=nd.get("alter", 0),
            octave=nd.get("octave", 0), rest=nd.get("rest", False),
            chord=nd.get("chord", False), grace=nd.get("grace", False),
            tie_start=nd.get("tie_start", False), tie_stop=nd.get("tie_stop", False),
            staccato=nd.get("staccato", False), fermata=nd.get("fermata", False),
            type=nd.get("type", ""), dots=nd.get("dots", 0),
            tuplet=tuple(nd["tuplet"]) if nd.get("tuplet") else None,
            x=nd.get("x"), img_x=nd.get("img_x"),
            measure_rest=nd.get("measure_rest", False),
        ))
    return out


def measures_to_dict(measures: list[Measure]) -> list[dict]:
    out = []
    for m in measures:
        out.append({
            "index": m.index, "number": m.number, "page": m.page,
            "beats": m.beats, "beat_type": m.beat_type, "fifths": m.fifths,
            "clefs": {str(k): list(v) for k, v in m.clefs.items()},
            "repeat_forward": m.repeat_forward, "repeat_backward": m.repeat_backward,
            "repeat_times": m.repeat_times, "ending_start": m.ending_start,
            "ending_stop": m.ending_stop, "new_system": m.new_system,
            "implicit": m.implicit, "has_explicit_time": m.has_explicit_time,
            "width": m.width, "flags": list(m.flags), "source": m.source,
            "notes": [
                {
                    "staff": n.staff, "voice": n.voice, "onset": _frac_to_str(n.onset),
                    "dur": _frac_to_str(n.dur), "midi": n.midi, "step": n.step,
                    "alter": n.alter, "octave": n.octave, "rest": n.rest,
                    "chord": n.chord, "grace": n.grace, "tie_start": n.tie_start,
                    "tie_stop": n.tie_stop, "staccato": n.staccato, "fermata": n.fermata,
                    "type": n.type, "dots": n.dots, "tuplet": list(n.tuplet) if n.tuplet else None,
                    "x": n.x, "img_x": n.img_x, "measure_rest": n.measure_rest,
                }
                for n in m.notes
            ],
            "directions": [
                {
                    "kind": d.kind, "onset": _frac_to_str(d.onset), "staff": d.staff,
                    "value": list(d.value) if isinstance(d.value, tuple) else d.value,
                }
                for d in m.directions
            ],
        })
    return out


def measures_from_dict(items: list[dict]) -> list[Measure]:
    out = []
    for d in items:
        m = Measure(
            index=d["index"], number=d["number"], page=d["page"],
            beats=d["beats"], beat_type=d["beat_type"], fifths=d["fifths"],
            clefs={int(k): tuple(v) for k, v in d.get("clefs", {}).items()},
            repeat_forward=d.get("repeat_forward", False),
            repeat_backward=d.get("repeat_backward", False),
            repeat_times=d.get("repeat_times", 2),
            ending_start=d.get("ending_start"),
            ending_stop=d.get("ending_stop", False),
            new_system=d.get("new_system", False),
            implicit=d.get("implicit", False),
            has_explicit_time=d.get("has_explicit_time", False),
            width=d.get("width"),
            flags=list(d.get("flags", [])),
            source=d.get("source", ""),
        )
        for nd in d.get("notes", []):
            m.notes.append(Note(
                staff=nd["staff"], voice=nd["voice"],
                onset=_str_to_frac(nd["onset"]), dur=_str_to_frac(nd["dur"]),
                midi=nd["midi"], step=nd.get("step", ""), alter=nd.get("alter", 0),
                octave=nd.get("octave", 0), rest=nd.get("rest", False),
                chord=nd.get("chord", False), grace=nd.get("grace", False),
                tie_start=nd.get("tie_start", False), tie_stop=nd.get("tie_stop", False),
                staccato=nd.get("staccato", False), fermata=nd.get("fermata", False),
                type=nd.get("type", ""), dots=nd.get("dots", 0),
                tuplet=tuple(nd["tuplet"]) if nd.get("tuplet") else None,
                x=nd.get("x"), img_x=nd.get("img_x"),
                measure_rest=nd.get("measure_rest", False),
            ))
        for dd in d.get("directions", []):
            val = dd["value"]
            if dd["kind"] == "octave" and isinstance(val, list):
                val = tuple(val)
            m.directions.append(Direction(dd["kind"], _str_to_frac(dd["onset"]), dd["staff"], val))
        out.append(m)
    return out
