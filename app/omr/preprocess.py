"""Image preparation for OMR.

Audiveris works best when the staff interline is ~20+ pixels. Web
screenshots of sheet music usually have an interline of ~10-12 px, so we
estimate the interline and upscale accordingly. Several variants (different
target interlines / binarisation) are produced so that recognition can be
run multiple times and the results cross-checked.
"""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image


def load_gray(path: Path) -> np.ndarray:
    im = Image.open(path)
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.alpha_composite(im)
        im = bg
    return np.array(im.convert("L"))


def estimate_interline(gray: np.ndarray) -> tuple[float, float]:
    """Return (line_thickness, interline) in pixels using vertical run lengths."""
    bw = gray < 160
    h, w = bw.shape
    cols = np.linspace(w * 0.1, w * 0.9, 120).astype(int)
    black_hist = np.zeros(64, int)
    combo_hist = np.zeros(128, int)
    for c in cols:
        col = bw[:, c].astype(np.int8)
        d = np.diff(np.concatenate([[0], col, [0]]))
        starts = np.where(d == 1)[0]
        ends = np.where(d == -1)[0]
        lens = ends - starts
        for i in range(len(starts) - 1):
            b = lens[i]
            if b < 64:
                black_hist[b] += 1
            combo = starts[i + 1] - starts[i]
            if combo < 128:
                combo_hist[combo] += 1
    line = int(np.argmax(black_hist[1:]) + 1)
    combo_hist[:line + 3] = 0
    k = int(np.argmax(combo_hist))
    # refine using neighbours
    lo, hi = max(k - 1, 0), min(k + 2, 128)
    weights = combo_hist[lo:hi]
    inter = float((np.arange(lo, hi) * weights).sum() / max(weights.sum(), 1))
    return float(line), inter


def prepare_variant(src: Path, dst: Path, target_interline: float,
                    binarize: bool = False, interline: float | None = None) -> dict:
    gray = load_gray(src)
    if interline is None:
        _, interline = estimate_interline(gray)
    # Suppress light-gray watermarks (e.g. corner IDs / pale logos) without touching dark ink
    gray = gray.copy()
    gray[gray > 218] = 255
    scale = max(1.0, target_interline / max(interline, 4.0))
    if scale > 1.01:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    if binarize:
        gray = cv2.GaussianBlur(gray, (3, 3), 0)
        _, gray = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    dst.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(dst), gray)
    return {"scale": scale, "interline": interline}


# Recognition variants: (name, target interline in px, binarize)
VARIANTS = [
    ("s20", 20.0, False),
    ("s24", 24.0, False),
    ("s28", 28.0, False),
]
