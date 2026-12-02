"""Build piano playback events from the notes and barlines in a MusicXML score."""
from __future__ import annotations

import logging
from collections.abc import Iterable

from music21 import chord, harmony, note, repeat, stream

log = logging.getLogger(__name__)


def _note_spans(elements: Iterable, playback_offset=0.0, score_offset=0.0):
    for element in elements:
        if isinstance(element, harmony.Harmony):
            continue
        if isinstance(element, note.Note):
            notes = (element,)
        elif isinstance(element, chord.Chord):
            notes = element.notes
        else:
            continue
        start = round(float(element.offset) + playback_offset, 6)
        end = round(float(element.offset + element.duration.quarterLength) + playback_offset, 6)
        score_start = round(float(element.offset) + score_offset, 6)
        for member in notes:
            if 0 <= member.pitch.midi <= 127:
                yield start, end, score_start, member.pitch.midi, member.tie.type if member.tie else None


def _part_events(part: stream.Part, repeat_bars: list[tuple[int, float]] | None = None) -> list[dict]:
    if repeat_bars is None:
        spans = _note_spans(part.flatten().notes)
    else:
        measures = list(part.getElementsByClass(stream.Measure))
        offsets = [float(measure.offset) for measure in measures]
        spans = (
            span
            for index, start in repeat_bars
            for span in _note_spans(measures[index].flatten().notes, start, offsets[index])
        )

    onsets: dict[float, dict[int, float]] = {}
    score_positions: dict[float, float] = {}
    pending_ties: dict[tuple[int, float], float] = {}
    for start, end, position, midi, tie_type in sorted(spans, key=lambda span: span[0]):
        attack = pending_ties.pop((midi, start), start) if tie_type in ("stop", "continue") else start
        chord_ends = onsets.setdefault(attack, {})
        chord_ends[midi] = max(chord_ends.get(midi, end), end)
        score_positions.setdefault(attack, position)
        if tie_type in ("start", "continue"):
            pending_ties[midi, end] = attack

    events = []
    for start, chord_ends in onsets.items():
        midis = sorted(chord_ends)
        durations = [round(chord_ends[midi] - start, 6) for midi in midis]
        event = {"t": start, "d": max(durations), "midis": midis, "durations": durations}
        if score_positions[start] != start:
            event["score_t"] = score_positions[start]
        events.append(event)
    return events


def _repeat_bar_positions(score: stream.Score) -> list[tuple[int, float]] | None:
    parts = list(score.parts)
    if not parts:
        return None
    measures = list(parts[0].getElementsByClass(stream.Measure))
    if not measures:
        return None
    expander = repeat.Expander(parts[0])
    if not expander.isExpandable():
        return None

    if any(len(part.getElementsByClass(stream.Measure)) != len(measures) for part in parts):
        log.warning("Skipping repeat expansion because the staves have different measure counts")
        return None

    # Reuse the same written measure offsets for both hands. Expanding each
    # staff separately uses its own note lengths and can shift the hands apart.
    offsets = [float(measure.offset) for measure in measures] + [float(score.highestTime)]
    positions = []
    start = 0.0
    for index in expander.measureMap():
        positions.append((index, start))
        start += offsets[index + 1] - offsets[index]
    return positions


def build_score_events(score: stream.Score) -> tuple[list[list[dict]], list[list[dict]]]:
    """Return written onsets for score editing and performance onsets for playback."""
    written = [_part_events(part) for part in score.parts]
    try:
        repeat_bars = _repeat_bar_positions(score)
    except (repeat.ExpanderException, ValueError) as exc:
        log.warning("Could not expand repeats: %s", exc)
        repeat_bars = None
    if repeat_bars is None:
        return written, written
    return written, [_part_events(part, repeat_bars) for part in score.parts]
