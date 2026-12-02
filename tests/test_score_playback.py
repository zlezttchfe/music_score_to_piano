import unittest

from music21 import bar, harmony, meter, note, stream, tie

from src.backend.playback import build_score_events


def measure(number, notes):
    result = stream.Measure(number=number)
    result.timeSignature = meter.TimeSignature("2/4")
    for offset, pitch, duration, tie_type in notes:
        element = note.Note(pitch, quarterLength=duration)
        if tie_type:
            element.tie = tie.Tie(tie_type)
        result.insert(offset, element)
    return result


class PlaybackTimelineTests(unittest.TestCase):
    def test_independent_durations_and_real_ties(self):
        score = stream.Score()
        part = stream.Part()
        part.insert(0, measure(1, [
            (0, "C4", 1, None), (0, "G4", 2, "start"),
            (0.5, "C4", 0.5, None),
        ]))
        part.insert(2, measure(2, [(0, "G4", 1, "stop")]))
        score.insert(0, part)

        written, playback = build_score_events(score)
        self.assertEqual(written, playback)
        self.assertEqual(playback[0][0]["midis"], [60, 67])
        self.assertEqual(playback[0][0]["durations"], [1, 3])
        self.assertEqual(playback[0][0]["d"], 3)
        self.assertEqual(playback[0][1]["t"], 0.5)
        self.assertEqual(playback[0][1]["midis"], [60])
        self.assertEqual(len(playback[0]), 2)

    def test_chord_symbols_are_not_piano_attacks(self):
        score = stream.Score()
        part = stream.Part()
        first = measure(1, [(0, "B4", 2, None)])
        first.insert(0, harmony.ChordSymbol("Am"))
        part.insert(0, first)
        score.insert(0, part)

        _, playback = build_score_events(score)
        self.assertEqual([event["midis"] for event in playback[0]], [[71]])

    def test_repeats_follow_one_measure_grid_for_both_hands(self):
        score = stream.Score()
        for pitch, note_duration in [("C4", 2), ("C3", 0.5)]:
            part = stream.Part()
            first = measure(1, [(0, pitch, note_duration, None)])
            first.leftBarline = bar.Repeat(direction="start")
            second = measure(2, [(0, pitch, note_duration, None)])
            second.rightBarline = bar.Repeat(direction="end")
            third = measure(3, [(0, pitch, note_duration, None)])
            for offset, item in [(0, first), (2, second), (4, third)]:
                part.insert(offset, item)
            score.insert(0, part)

        written, playback = build_score_events(score)
        self.assertEqual([e["t"] for e in written[0]], [0, 2, 4])
        for part in playback:
            self.assertEqual([e["t"] for e in part], [0, 2, 4, 6, 8])
            self.assertEqual([e.get("score_t", e["t"]) for e in part], [0, 2, 0, 2, 4])


if __name__ == "__main__":
    unittest.main()
