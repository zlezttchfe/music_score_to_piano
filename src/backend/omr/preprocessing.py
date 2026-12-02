"""Prepare score images without changing their page order or aspect ratio."""
from __future__ import annotations

from itertools import groupby
from math import sqrt
from pathlib import Path
from statistics import median

from PIL import Image, ImageChops, ImageOps, ImageStat

from .base import OmrError

_PIXEL_LIMIT = 18_000_000  # Leave room below Audiveris's 20 MP limit.


def _otsu_threshold(gray_img: Image.Image) -> int:
    hist = gray_img.histogram()
    total = sum(hist)
    sum_total = sum(i * count for i, count in enumerate(hist))
    sum_bg = w_bg = 0
    max_var = -1.0
    threshold = 128
    for i, count in enumerate(hist):
        w_bg += count
        if w_bg == 0:
            continue
        w_fg = total - w_bg
        if w_fg == 0:
            break
        sum_bg += i * count
        difference = sum_bg / w_bg - (sum_total - sum_bg) / w_fg
        variance = w_bg * w_fg * difference**2
        if variance > max_var:
            max_var = variance
            threshold = i
    return threshold


def _binarize_otsu(image: Image.Image) -> Image.Image:
    gray = image.convert("L")
    threshold = _otsu_threshold(gray)
    return gray.point([0] * (threshold + 1) + [255] * (255 - threshold))


def _classify_image(image: Image.Image) -> str:
    width, height = image.size
    sample = image.resize((min(width, 128), min(height, 128)), Image.Resampling.NEAREST)
    hist = sample.convert("L").histogram()
    extremes = sum(hist[:100]) + sum(hist[201:])
    red, green, blue = sample.convert("RGB").split()
    color_deviation = (
        ImageStat.Stat(ImageChops.difference(red, green)).mean[0]
        + ImageStat.Stat(ImageChops.difference(red, blue)).mean[0]
    ) / 2
    return "digital" if extremes > 0.85 * sample.width * sample.height and color_deviation < 10 else "photo"


def _estimate_interline(binary: Image.Image) -> float | None:
    # Strong horizontal runs mark staff lines; five equally spaced peaks
    # distinguish them from page margins, beams and isolated text.
    projection = binary.resize((1, binary.height), Image.Resampling.BOX).tobytes()
    peaks = []
    for is_line, run in groupby(enumerate(projection), key=lambda row: row[1] < 196):
        if is_line:
            rows = [y for y, _ in run]
            peaks.append((rows[0] + rows[-1]) / 2)
    gaps = [b - a for a, b in zip(peaks, peaks[1:])]
    matches = []
    for index in range(len(gaps) - 3):
        window = gaps[index:index + 4]
        spacing = median(window)
        if 4 <= spacing <= 80 and all(abs(gap - spacing) <= max(1, spacing * 0.12) for gap in window):
            matches.append(spacing)
    return median(matches) if len(matches) >= 2 else None


def _prepare_page(path: Path, *, alternate: bool, enlarge: bool) -> Image.Image:
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source)
        if "A" in image.getbands() or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba)
        digital = _classify_image(image) == "digital"
        gray = image.convert("L")

    interline = _estimate_interline(_binarize_otsu(gray))
    scale = 1.0
    if interline is not None:
        # Audiveris may discard a page at 10 pixels. Keep naturally clear scores
        # at their original scale unless staff/clef recognition needs a second pass.
        if enlarge and not alternate and interline < 14:
            scale = min(3.0, max(2.0, 20 / interline))
        elif interline < 10.5 or (enlarge and interline < 14):
            scale = min(3.0, 18 / interline)
    elif (alternate or enlarge) and gray.width < 1600:
        scale = 1.6
    scale = min(scale, sqrt(_PIXEL_LIMIT / (gray.width * gray.height)))
    if scale != 1:
        size = tuple(max(1, int(dimension * scale)) for dimension in gray.size)
        gray = gray.resize(size, Image.Resampling.LANCZOS)

    if digital != alternate:
        return _binarize_otsu(gray)
    return gray


def write_book(image_paths: list[Path], target: Path, *, alternate: bool, enlarge: bool) -> None:
    pages = []
    try:
        for number, path in enumerate(image_paths, 1):
            try:
                pages.append(_prepare_page(path, alternate=alternate, enlarge=enlarge))
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                raise OmrError(f"第 {number} 页无法读取图片（{path.name}）：{exc}") from exc
        pages[0].save(
            target, save_all=True, append_images=pages[1:], compression="tiff_deflate"
        )
    finally:
        for page in pages:
            page.close()
