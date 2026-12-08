"""Offline visual & OCR extraction of score-level markings that OMR engines often miss:
  1. Tempo markings (♩ = 50, ♩ = 130, Andantino ♩ = 85, ...) via RapidOCR.
  2. 8va / 8vb octave-shift dashed lines via OpenCV dash-chain tracking + RapidOCR guard.
"""
from __future__ import annotations

import re
import threading
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .layout import MeasureBox
from .mxl import Direction, Measure
from .preprocess import estimate_interline, load_gray

_ocr_lock = threading.Lock()
_ocr_inst = None

NON_OTTAVA_WORDS = re.compile(r"(rit|rall|cresc|dim|decresc|accel|molto|poco|sempre|ped|led|sim|allarg)", re.I)


def _get_ocr():
    global _ocr_inst
    with _ocr_lock:
        if _ocr_inst is None:
            from rapidocr import RapidOCR
            _ocr_inst = RapidOCR()
        return _ocr_inst


def detect_tempo_ocr(page0_path: Path) -> float | None:
    """Read printed tempo (e.g. '♩ = 130', '♩ = 50') from the top 32% of page 1."""
    try:
        im = Image.open(page0_path).convert("RGB")
        crop = np.array(im.crop((0, 0, im.width, int(im.height * 0.34))))
        ocr = _get_ocr()
        res = ocr(crop)
        if not res or not res.txts:
            return None
        boxes = res.boxes if res.boxes is not None else []
        txts = list(res.txts)
        scores = list(res.scores) if res.scores is not None else [1.0] * len(txts)

        # Pass 1: single text box containing '=' followed by a 2-3 digit BPM
        cands: list[tuple[float, float]] = []
        for txt, sc in zip(txts, scores):
            if "=" not in txt:
                continue
            after = txt.split("=", 1)[1].strip()
            cleaned = after.translate(str.maketrans({"o": "0", "O": "0", "°": "0", "º": "0", "l": "1", "I": "1"}))
            m = re.match(r"^(\d{2,3})\b", cleaned)
            if m:
                v = float(m.group(1))
                if 28 <= v <= 260:
                    cands.append((sc, v))
        if cands:
            cands.sort(reverse=True)
            return cands[0][1]

        # Pass 2: '=' and number split into adjacent boxes on the same horizontal row
        eq_boxes = []
        num_boxes = []
        for box, txt, sc in zip(boxes, txts, scores):
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            cx, cy = (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0
            if "=" in txt:
                eq_boxes.append((max(xs), cy))
            m = re.match(r"^(\d{2,3})$", txt.strip())
            if m:
                v = float(m.group(1))
                if 28 <= v <= 260:
                    num_boxes.append((min(xs), cy, v, sc))
        for ex, ey in eq_boxes:
            near = [(nx - ex, v, sc) for nx, ny, v, sc in num_boxes if -5 <= nx - ex <= 80 and abs(ny - ey) <= 22]
            if near:
                near.sort()
                return near[0][1]
    except Exception:
        return None
    return None


def _is_non_ottava_label(gray: np.ndarray, x0: int, ym: float) -> bool:
    """Check the tiny region to the left of a dashed line; reject rit./cresc./dim. etc."""
    H, W = gray.shape
    lx0 = max(0, x0 - 95)
    lx1 = min(W, x0 + 6)
    ly0 = max(0, int(ym) - 22)
    ly1 = min(H, int(ym) + 22)
    if lx1 - lx0 < 12 or ly1 - ly0 < 10:
        return False
    patch = gray[ly0:ly1, lx0:lx1]
    up = cv2.resize(patch, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
    rgb = cv2.cvtColor(up, cv2.COLOR_GRAY2RGB)
    try:
        res = _get_ocr()(rgb)
        joined = " ".join(res.txts or [])
        if NON_OTTAVA_WORDS.search(joined):
            return True
    except Exception:
        pass
    return False


def detect_ottavas_visual(
    page_images: list[Path],
    measures: list[Measure],
    boxes: list[MeasureBox | None],
) -> list[dict]:
    """Detect 8va (above staff 1) and 8vb (below staff 2) dashed spans on all pages.

    Returns list of dicts:
      {staff, kind ('8va'|'8vb'), start_mi, start_q, end_mi, end_q, page}
    """
    raw_spans: list[dict] = []
    for pg_idx, img_path in enumerate(page_images):
        gray = load_gray(img_path)
        _, inter = estimate_interline(gray)
        bw = (gray < 170).astype(np.uint8)
        H, W = bw.shape

        # Group measures on this page by system
        systems: dict[int, list[tuple[int, MeasureBox]]] = {}
        for m in measures:
            if m.page == pg_idx and m.index < len(boxes) and boxes[m.index] is not None:
                b = boxes[m.index]
                systems.setdefault(b.system, []).append((m.index, b))

        sorted_sys = sorted(systems.items())
        sys_bounds = []
        for si, blist in sorted_sys:
            blist.sort(key=lambda item: item[1].left)
            sys_bounds.append((
                si,
                blist,
                max(0, int(min(b.left for _, b in blist))),
                min(W, int(max(b.right for _, b in blist))),
                int(min(b.top for _, b in blist)),
                int(max(b.bottom for _, b in blist)),
            ))

        for pos_idx, (si, blist, s_left, s_right, s_top, s_bot) in enumerate(sys_bounds):
            # Clamp above/below zones to the midpoint between adjacent systems so a line
            # above system k+1 (8va) is never misattributed as 8vb of system k!
            prev_mid = int((sys_bounds[pos_idx - 1][5] + s_top) / 2) if pos_idx > 0 else 0
            next_mid = int((s_bot + sys_bounds[pos_idx + 1][4]) / 2) if pos_idx + 1 < len(sys_bounds) else H

            y_va_0 = max(prev_mid, max(0, s_top - int(inter * 7.8)))
            y_va_1 = max(y_va_0, s_top - int(inter * 1.3))
            y_vb_0 = min(H, s_bot + int(inter * 1.3))
            y_vb_1 = min(next_mid, min(H, s_bot + int(inter * 7.8)))

            zones = [
                (1, "8va", y_va_0, y_va_1),
                (2, "8vb", y_vb_0, y_vb_1),
            ]
            for staff, kind, y0, y1 in zones:
                if y1 - y0 < 8 or s_right - s_left < 60:
                    continue
                strip = bw[y0:y1, s_left:s_right]
                num, _, stats, _ = cv2.connectedComponentsWithStats(strip)
                dashes = []
                for k in range(1, num):
                    x, y, w, h, area = stats[k]
                    if 3 <= w <= 15 and 1 <= h <= 4 and w >= h * 1.35:
                        dashes.append((x + s_left, x + w + s_left, y + h / 2.0 + y0))
                if len(dashes) < 6:
                    continue
                dashes.sort(key=lambda d: d[2])
                clusters: list[list[tuple]] = []
                for d in dashes:
                    if clusters and abs(d[2] - clusters[-1][-1][2]) <= 2.5:
                        clusters[-1].append(d)
                    else:
                        clusters.append([d])
                for cl in clusters:
                    if len(cl) < 6:
                        continue
                    cl.sort(key=lambda d: d[0])
                    chains = [[cl[0]]]
                    for d in cl[1:]:
                        gap = d[0] - chains[-1][-1][1]
                        if 2 <= gap <= 20:
                            chains[-1].append(d)
                        elif gap < 2:
                            continue
                        else:
                            chains.append([d])
                    for ch in chains:
                        if len(ch) < 6:
                            continue
                        x0_c, x1_c = ch[0][0], ch[-1][1]
                        ym = sum(d[2] for d in ch) / len(ch)
                        if _is_non_ottava_label(gray, x0_c, ym):
                            continue

                        # Map x0_c (accounting for ~32px '8va' label to its left) to start measure & beat
                        eff_x0 = x0_c - 32
                        start_mi, start_b = blist[0]
                        for mi, b in blist:
                            if b.left - 18 <= eff_x0 <= b.right:
                                start_mi, start_b = mi, b
                                break
                        end_mi, end_b = blist[-1]
                        for mi, b in reversed(blist):
                            if b.left <= x1_c + 12:
                                end_mi, end_b = mi, b
                                break

                        # Compute beat inside start measure
                        sm = measures[start_mi]
                        frac_start = (eff_x0 - start_b.left) / max(start_b.right - start_b.left, 1.0)
                        if frac_start <= 0.30 or (start_mi == blist[0][0] and frac_start <= 0.55):
                            start_q = Fraction(0)
                        else:
                            # Snap to nearest quarter note
                            q_est = round(frac_start * float(sm.nominal))
                            start_q = Fraction(max(0, min(int(sm.nominal) - 1, q_est)))

                        em = measures[end_mi]
                        # If line ends near right barline of end_mi, include the whole measure
                        if x1_c >= end_b.right - 26:
                            end_q = em.nominal
                        else:
                            frac_end = (x1_c - end_b.left) / max(end_b.right - end_b.left, 1.0)
                            q_est = max(1, round(frac_end * float(em.nominal)))
                            end_q = min(em.nominal, Fraction(q_est))

                        raw_spans.append({
                            "staff": staff,
                            "kind": kind,
                            "start_mi": start_mi,
                            "start_q": start_q,
                            "end_mi": end_mi,
                            "end_q": end_q,
                            "at_sys_end": x1_c >= s_right - 26,
                            "at_sys_start": start_mi == blist[0][0] and start_q == 0,
                        })

    # Merge contiguous system spans of the same (staff, kind)
    raw_spans.sort(key=lambda s: (s["staff"], s["start_mi"], s["start_q"]))
    merged: list[dict] = []
    for sp in raw_spans:
        if (merged
                and merged[-1]["staff"] == sp["staff"]
                and merged[-1]["kind"] == sp["kind"]
                and merged[-1]["at_sys_end"]
                and sp["at_sys_start"]
                and sp["start_mi"] == merged[-1]["end_mi"] + 1):
            merged[-1]["end_mi"] = sp["end_mi"]
            merged[-1]["end_q"] = sp["end_q"]
            merged[-1]["at_sys_end"] = sp["at_sys_end"]
        else:
            merged.append(sp)
    return merged


def apply_visual_metadata(
    page_images: list[Path],
    measures: list[Measure],
    boxes: list[MeasureBox | None],
) -> list[str]:
    """Apply OCR tempo and visual 8va/8vb spans to measures. Returns log notes."""
    notes: list[str] = []
    if not page_images or not measures:
        return notes

    # 1. Tempo via RapidOCR (highly reliable on printed scores)
    bpm = detect_tempo_ocr(page_images[0])
    if bpm is not None:
        measures[0].directions = [d for d in measures[0].directions if d.kind != "tempo"]
        measures[0].directions.insert(0, Direction("tempo", Fraction(0), 1, bpm))
        notes.append(f"OCR识别速度: ♩={int(round(bpm))}")

    # 2. Visual 8va / 8vb spans
    spans = detect_ottavas_visual(page_images, measures, boxes)
    if spans:
        # Clear Audiveris's error-prone octave directions (which frequently miss 8vb or never stop 8va)
        for m in measures:
            m.directions = [d for d in m.directions if d.kind != "octave"]
        for sp in spans:
            dtype = "down" if sp["kind"] == "8va" else "up"
            measures[sp["start_mi"]].directions.append(
                Direction("octave", sp["start_q"], sp["staff"], (dtype, 8))
            )
            measures[sp["end_mi"]].directions.append(
                Direction("octave", sp["end_q"], sp["staff"], ("stop", 8))
            )
            notes.append(f"视觉检测八度: S{sp['staff']} {sp['kind']} M{sp['start_mi']+1}–M{sp['end_mi']+1}")
    else:
        # Safety net: if no visual dashed lines were found, strip any unterminated Audiveris octave
        # shifts that would otherwise leak through the entire rest of the song
        open_oct: dict[int, list[tuple[Measure, Direction]]] = {}
        for m in measures:
            for d in list(m.directions):
                if d.kind != "octave":
                    continue
                typ = d.value[0] if isinstance(d.value, tuple) else ""
                if typ in ("down", "up"):
                    open_oct.setdefault(d.staff, []).append((m, d))
                elif typ == "stop":
                    open_oct.pop(d.staff, None)
        for staff, items in open_oct.items():
            for m, d in items:
                if d in m.directions:
                    m.directions.remove(d)
            notes.append(f"已移除未闭合的误报八度线(S{staff})")

    return notes
