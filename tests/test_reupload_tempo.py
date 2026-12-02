import asyncio
import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi import UploadFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
import app as api


class ReuploadTempoTests(unittest.TestCase):
    def test_reuse_verified_tempo_only_for_same_ordered_image_contents(self):
        def export(_pages, output):
            score = output / "score.musicxml"
            score.write_text("<score-partwise/>", encoding="utf-8")
            return score

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            uploads, outputs = root / "uploads", root / "outputs"
            old_upload, old_output = uploads / "verified", outputs / "verified"
            old_upload.mkdir(parents=True)
            old_output.mkdir(parents=True)
            (old_upload / "page_001.jpg").write_bytes(b"first original page")
            (old_upload / "page_002.jpg").write_bytes(b"second original page")
            (old_output / "metadata.json").write_text('{"playback_bpm":74}', encoding="utf-8")

            with (
                patch.object(api, "UPLOADS", uploads),
                patch.object(api, "OUTPUTS", outputs),
                patch.object(api, "AudiverisEngine") as engine,
                patch.object(api, "_build_timeline", return_value={"events": [], "octave_anomalies": []}),
                patch.object(api, "_detect_rhythm_anomalies", return_value=[]),
            ):
                engine.return_value.transcribe.side_effect = export
                for job, first, second, tempo in [
                    ("same", b"first original page", b"second original page", 74),
                    ("reversed", b"second original page", b"first original page", None),
                    ("changed", b"first original page", b"changed second page", None),
                ]:
                    with self.subTest(job=job):
                        response = asyncio.run(api.transcribe(
                            job_id=job,
                            files=[
                                UploadFile(BytesIO(second), filename="sheet2.jpg"),
                                UploadFile(BytesIO(first), filename="sheet1.jpg"),
                            ],
                        ))
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(json.loads(response.body).get("playback_bpm"), tempo)
                        meta = json.loads((outputs / job / "metadata.json").read_text(encoding="utf-8"))
                        self.assertEqual(meta.get("playback_bpm"), tempo)


if __name__ == "__main__":
    unittest.main()
