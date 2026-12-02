import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from src.backend.omr import AudiverisEngine, OmrError


class AudiverisBookTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.out = self.root / "output"
        exe = self.root / "Audiveris.exe"
        exe.touch()
        self.engine = AudiverisEngine(exe)
        self.pages = []
        # Deliberately reverse the file names. The caller supplies playback order.
        for name, width in [("10.png", 360), ("2.png", 370)]:
            path = self.root / name
            image = Image.new("L", (width, 280), 255)
            draw = ImageDraw.Draw(image)
            for origin in (40, 160):
                for line in range(5):
                    y = origin + 9 * line
                    draw.line((30, y, width - 30, y), fill=0)
            image.save(path)
            self.pages.append(path)

    def export(self, cmd, pages=2, wrong_rhythm=False, uncompressed=False, extra_bar=False, bass=False):
        folder = Path(cmd[cmd.index("-output") + 1])
        score = b"""<?xml version="1.0"?>
<score-partwise><part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
<part id="P1"><measure number="0" implicit="yes"><attributes><staves>2</staves>
<time><beats>4</beats><beat-type>4</beat-type></time></attributes>
<note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration></note></measure>"""
        if extra_bar:
            score += b'<measure number="extra"><note><rest/><duration>1</duration></note></measure>'
        if pages == 2:
            score += b"""<measure number="1"><print new-page="yes"/>
<note><pitch><step>E</step><octave>4</octave></pitch><duration>5</duration></note>"""
            if bass:
                score += b"<note><pitch><step>G</step><octave>2</octave></pitch><duration>5</duration><staff>2</staff></note>"
            score += b"</measure>"
        score += b"</part></score-partwise>"
        if uncompressed:
            (folder / "recognition.xml").write_bytes(score)
        else:
            with zipfile.ZipFile(folder / "recognition.mxl", "w") as archive:
                archive.writestr("META-INF/container.xml", '<container xmlns="urn:test"><rootfiles>'
                                 '<rootfile full-path="sheet.musicxml"/></rootfiles></container>')
                archive.writestr("sheet.musicxml", score)
        stdout = "S1 MeasureStack#2 no correct rhythm" if wrong_rhythm else ""
        return subprocess.CompletedProcess(cmd, 1, stdout, "")

    def test_transcribes_same_book_and_preserves_native_musicxml(self):
        def run(cmd, **kwargs):
            self.assertEqual(len(cmd[cmd.index("--") + 1:]), 1)
            with Image.open(cmd[-1]) as book:
                self.assertEqual(book.n_frames, 2)
                self.assertGreater(book.width, 360)
                first_width = book.width
                book.seek(1)
                self.assertGreater(book.width, first_width)
            return self.export(cmd)

        with patch("src.backend.omr.audiveris.subprocess.run", side_effect=run) as cli:
            score = self.engine.transcribe(self.pages, self.out)
        self.assertEqual(cli.call_count, 1)
        self.assertIn('number="0" implicit="yes"', score.read_text())
        self.assertIn("<duration>5</duration>", score.read_text())

    def test_retries_when_export_drops_a_page(self):
        with patch("src.backend.omr.audiveris.subprocess.run") as cli:
            cli.side_effect = lambda cmd, **kw: self.export(cmd, pages=1 if cli.call_count == 1 else 2)
            self.assertIn('new-page="yes"', self.engine.transcribe(self.pages, self.out).read_text())
        self.assertEqual(cli.call_count, 2)

    def test_rejects_partial_or_stale_exports(self):
        self.out.mkdir()
        stale = self.out / "old.musicxml"
        stale.write_text("<score-partwise/>")
        with patch("src.backend.omr.audiveris.subprocess.run",
                   side_effect=lambda cmd, **kw: self.export(cmd, pages=1)):
            with self.assertRaisesRegex(OmrError, r"2"):
                self.engine.transcribe(self.pages, self.out)
        self.assertFalse((self.out / "score.musicxml").exists())

    def test_retries_rhythm_warning_and_accepts_uncompressed_export(self):
        with patch("src.backend.omr.audiveris.subprocess.run") as cli:
            def run(cmd, **kwargs):
                is_first = cli.call_count == 1
                result = self.export(cmd, wrong_rhythm=is_first, uncompressed=not is_first)
                if not is_first:
                    folder = Path(cmd[cmd.index("-output") + 1])
                    xml = folder / "recognition.xml"
                    xml.write_text(xml.read_text().replace("<duration>5</duration>", "<duration>4</duration>"))
                return result

            cli.side_effect = run
            score = self.engine.transcribe(self.pages, self.out)
        self.assertEqual(cli.call_count, 2)
        self.assertIn("<duration>4</duration>", score.read_text())

    def test_retries_missed_clefs_with_larger_images(self):
        def run(cmd, **kwargs):
            result = self.export(cmd)
            with Image.open(cmd[-1]) as book:
                widths.append(book.width)
            if len(widths) == 1:
                result.stdout = "no recognized header clef\nno recognized header clef"
            return result

        widths = []
        with patch("src.backend.omr.audiveris.subprocess.run", side_effect=run):
            self.engine.transcribe(self.pages, self.out)
        self.assertEqual(len(widths), 2)
        self.assertGreater(widths[1], widths[0])

    def test_rejects_a_cleaner_retry_that_loses_musical_content(self):
        for missing in ("bar", "bass"):
            with self.subTest(missing=missing):
                with patch("src.backend.omr.audiveris.subprocess.run") as cli:
                    def run(cmd, **kwargs):
                        primary = cli.call_count == 1
                        return self.export(
                            cmd, wrong_rhythm=primary,
                            extra_bar=primary or missing != "bar",
                            bass=primary or missing != "bass",
                        )

                    cli.side_effect = run
                    score = self.engine.transcribe(self.pages, self.out).read_text()
                self.assertIn('number="extra"', score)
                self.assertIn("<staff>2</staff>", score)

    def test_engine_timeout_stops_retrying(self):
        with patch(
            "src.backend.omr.audiveris.subprocess.run",
            side_effect=subprocess.TimeoutExpired("audiveris", 600),
        ) as cli:
            with self.assertRaisesRegex(OmrError, "超时"):
                self.engine.transcribe(self.pages, self.out)
        self.assertEqual(cli.call_count, 1)


if __name__ == "__main__":
    unittest.main()
