"""Wrapper around the homr deep-learning OMR engine (UNet + TrOMR Transformer).

Invokes homr.main.process_image per page inside one child Python process so:
  - ONNX models load only once per job
  - Each page produces its own <stem>.musicxml without relieur deleting pages
  - Process memory is reclaimed cleanly after each job
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def _run_batch_entry(img_paths: list[str]) -> None:
    from homr.main import ProcessingConfig, XmlGeneratorArguments, download_weights, process_image

    download_weights(segnet_use_gpu=False, transformer_use_gpu=False, coreml_encoder=False)
    cfg = ProcessingConfig(
        enable_debug=False,
        enable_cache=False,
        write_staff_positions=False,
        read_staff_positions=False,
        selected_staff=-1,
        transformer_use_gpu=False,
        segnet_use_gpu=False,
        coreml_encoder=False,
        title_detection=False,
    )
    xml_args = XmlGeneratorArguments(large_page=False, metronome=None, tempo=None)
    for p in img_paths:
        try:
            process_image(p, cfg, xml_args)
        except Exception as exc:
            print(f"[homr error] {p}: {exc}", flush=True)


def run_homr(images: list[Path], out_dir: Path, timeout: int = 1200) -> list[tuple[Path, Path | None]]:
    """Run homr on one or more original images, producing one .musicxml per page."""
    out_dir.mkdir(parents=True, exist_ok=True)
    work_imgs: list[Path] = []
    for idx, src in enumerate(images):
        dst = out_dir / f"homr_p{idx}{src.suffix.lower() or '.jpg'}"
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            shutil.copy2(src, dst)
        work_imgs.append(dst)

    cmd = [sys.executable, "-m", "app.omr.homr_engine"] + [str(p) for p in work_imgs]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(cmd, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=timeout, creationflags=flags)
    (out_dir / "homr_stdout.log").write_bytes(proc.stdout or b"")

    results: list[tuple[Path, Path | None]] = []
    for src, work_img in zip(images, work_imgs):
        xml_path = work_img.with_suffix(".musicxml")
        results.append((src, xml_path if xml_path.exists() else None))
    return results


if __name__ == "__main__":
    _run_batch_entry(sys.argv[1:])
