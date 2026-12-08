"""Thin wrapper around the Audiveris command line."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_LOCAL_AUDIVERIS = ROOT / "tools" / "audiveris" / "Audiveris" / "Audiveris.exe"
_SYSTEM_CANDIDATES = [
    _LOCAL_AUDIVERIS,
    Path(r"C:\Program Files\Audiveris\Audiveris.exe"),
    Path(r"C:\Program Files (x86)\Audiveris\Audiveris.exe"),
]


def find_audiveris() -> Path:
    env_p = os.environ.get("AUDIVERIS_PATH")
    if env_p and Path(env_p).exists():
        return Path(env_p)
    for p in _SYSTEM_CANDIDATES:
        if p.exists():
            return p
    return _LOCAL_AUDIVERIS


AUDIVERIS = find_audiveris()

# Book-level options applied to every run.
OPTIONS: list[str] = []


def run_audiveris(images: list[Path], out_dir: Path, timeout: int = 900) -> list[tuple[Path, Path | None, Path | None]]:
    """Run Audiveris in batch mode on several images in one JVM.

    Returns, for each image, (image, mxl_path or None, omr_path or None).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    exe = find_audiveris()
    if not exe.exists():
        raise FileNotFoundError(
            f"未找到 Audiveris.exe（已检查 {exe} 与 C:\\Program Files\\Audiveris\\Audiveris.exe），请按 README 安装 Audiveris。"
        )
    cmd = [str(exe), "-batch", "-export", "-output", str(out_dir)]
    for o in OPTIONS:
        cmd += ["-option", o]
    cmd += ["--"] + [str(p) for p in images]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=timeout, creationflags=flags)
    (out_dir / "audiveris_stdout.log").write_bytes(proc.stdout or b"")
    results = []
    for img in images:
        stem = Path(img).stem
        mxl = out_dir / f"{stem}.mxl"
        if not mxl.exists():
            # multi-movement output: stem.mvt1.mxl
            cands = sorted(out_dir.glob(f"{stem}.mvt*.mxl"))
            mxl = cands[0] if cands else None
        omr = out_dir / f"{stem}.omr"
        results.append((Path(img), mxl if mxl and mxl.exists() else None,
                        omr if omr.exists() else None))
    return results
