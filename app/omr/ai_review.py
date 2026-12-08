"""Multimodal LLM (Vision API) reviewer for sheet music OMR.

Supports three wire protocols natively:
  - openai    (OpenAI, OpenRouter, Qwen-VL, GLM-4V, custom relay APIs)
  - gemini    (Google Gemini native REST API)
  - anthropic (Anthropic Claude native Messages API)

Two-stage cost-effective review strategy:
  1. Global metadata review: tempo (♩=XX), time/key signature, 8va/8vb spans,
     and repeats/voltas, using annotated page images labeled with [M1], [M2]...
  2. Suspect measure adjudication: crops ONLY flagged/disputed measures (with
     the system's clef+key header stitched on the left!) and asks the VLM to
     adjudicate between Audiveris and homr. Every proposed edit must pass a
     strict rhythm & pitch safety gate before replacing local notes.
"""
from __future__ import annotations

import base64
import copy
import io
import json
import re
import time
from fractions import Fraction
from pathlib import Path
from typing import Callable

import requests
from PIL import Image, ImageDraw, ImageFont

from .layout import MeasureBox
from .mxl import Direction, Measure, Note, STEP_SEMI
from .repair import measure_status

Progress = Callable[[float, str], None]

NOTE_RE = re.compile(r"^([A-Ga-g])(#{1,2}|b{1,2})?(\d)$")
FIFTHS_NAMES = {
    -7: "7 flats (Cb)", -6: "6 flats (Gb)", -5: "5 flats (Db)", -4: "4 flats (Ab)",
    -3: "3 flats (Eb/Cm)", -2: "2 flats (Bb/Gm)", -1: "1 flat (F/Dm)", 0: "0 (C/Am)",
    1: "1 sharp (G/Em)", 2: "2 sharps (D/Bm)", 3: "3 sharps (A/F#m)",
    4: "4 sharps (E/C#m)", 5: "5 sharps (B/G#m)", 6: "6 sharps (F#)", 7: "7 sharps (C#)",
}


def _img_to_b64_jpeg(im: Image.Image, max_width: int = 1280, quality: int = 86) -> tuple[str, str]:
    if im.mode != "RGB":
        im = im.convert("RGB")
    if im.width > max_width:
        h = int(im.height * max_width / im.width)
        im = im.resize((max_width, h), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


def _extract_json(text: str) -> dict:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("模型返回了空内容（常见原因：思考模型输出长度受限或模型不支持看图）")
    # Prefer fenced ```json ... ``` block (take the last one in case reasoning mentioned one earlier)
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if fenced:
        for block in reversed(fenced):
            try:
                return json.loads(block)
            except Exception:
                continue
    i = raw.find("{")
    j = raw.rfind("}")
    if i != -1 and j > i:
        return json.loads(raw[i : j + 1])
    raise ValueError(f"模型未返回有效 JSON，原始回复片段：{raw[:180]}")


def call_vision_llm(cfg: dict, prompt: str, images: list[tuple[str, str]],
                    system: str = "", timeout: int = 240, max_tokens: int = 24576) -> str:
    """Call the configured vision LLM with a prompt and list of (b64, mime) images."""
    provider = (cfg.get("provider") or "openai").lower().strip()
    api_key = (cfg.get("api_key") or "").strip()
    model = (cfg.get("model") or "").strip()
    base_url = (cfg.get("base_url") or "").strip().rstrip("/")

    if not api_key:
        raise RuntimeError("未配置 API Key")
    if not model:
        raise RuntimeError("未配置模型名称")

    last_err: Exception | None = None
    for attempt in range(2):
        try:
            return _call_vision_llm_once(provider, base_url, api_key, model, prompt, images, system, timeout, max_tokens)
        except (requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ConnectionError,
                requests.exceptions.ReadTimeout) as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(1.5)
                continue
            raise RuntimeError(f"网络中断或超时（已重试）：{exc}")
    raise RuntimeError(str(last_err))


def _call_vision_llm_once(provider: str, base_url: str, api_key: str, model: str,
                          prompt: str, images: list[tuple[str, str]],
                          system: str, timeout: int, max_tokens: int) -> str:
    if provider == "gemini":
        base = base_url or "https://generativelanguage.googleapis.com"
        if "/models/" in base:
            url = base
        else:
            url = f"{base}/v1beta/models/{model}:generateContent"
        parts: list[dict] = []
        if system:
            parts.append({"text": system + "\n\n" + prompt})
        else:
            parts.append({"text": prompt})
        for b64, mime in images:
            parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": max_tokens},
        }
        resp = requests.post(url, params={"key": api_key}, json=payload, timeout=timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"Gemini API 错误 ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        cands = data.get("candidates") or []
        if not cands:
            raise RuntimeError(f"Gemini 未返回内容: {str(data)[:260]}")
        texts = [p.get("text", "") for p in cands[0].get("content", {}).get("parts", []) if not p.get("thought")]
        out = "\n".join(t for t in texts if t).strip()
        if not out:
            raise RuntimeError(f"Gemini 返回空内容（finishReason={cands[0].get('finishReason')}）")
        return out

    if provider == "anthropic":
        base = base_url or "https://api.anthropic.com"
        url = base if base.endswith("/messages") else f"{base}/v1/messages"
        content: list[dict] = []
        for b64, mime in images:
            content.append({
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": b64},
            })
        content.append({"type": "text", "text": prompt})
        payload = {
            "model": model,
            "max_tokens": min(max_tokens, 16384),
            "temperature": 0.1,
            "messages": [{"role": "user", "content": content}],
        }
        if system:
            payload["system"] = system
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"Anthropic API 错误 ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        texts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
        out = "\n".join(texts).strip()
        if not out:
            raise RuntimeError(f"Anthropic 返回空内容（stop_reason={data.get('stop_reason')}）")
        return out

    # Default: OpenAI-compatible chat completions (supports thinking/reasoning models like DeepSeek V4)
    base = base_url or "https://api.openai.com/v1"
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    user_content: list[dict] = [{"type": "text", "text": prompt}]
    for b64, mime in images:
        user_content.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64}", "detail": "high"},
        })
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user_content})
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if resp.status_code >= 400:
        raise RuntimeError(f"API 错误 ({resp.status_code}): {resp.text[:300]}")
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"API 未返回有效结果: {str(data)[:260]}")
    ch0 = choices[0]
    msg_obj = ch0.get("message") or {}
    msg = msg_obj.get("content", "")
    if isinstance(msg, list):
        msg = "\n".join(x.get("text", "") for x in msg if isinstance(x, dict))
    out = str(msg or "").strip()
    if not out:
        fr = ch0.get("finish_reason")
        if fr == "length":
            raise RuntimeError("模型思考耗时过长导致输出被截断（finish_reason=length），未能生成最终答案")
        raise RuntimeError(f"模型返回了空内容（finish_reason={fr}）")
    return out


def test_connection(cfg: dict) -> dict:
    """Verify API credentials, endpoint, and multimodal image capability."""
    im = Image.new("RGB", (96, 96), (255, 255, 255))
    d = ImageDraw.Draw(im)
    d.rectangle([8, 8, 88, 88], outline=(30, 80, 220), width=4)
    d.text((34, 38), "OK", fill=(0, 0, 0), font=_get_font(22))
    img_b64 = _img_to_b64_jpeg(im, max_width=96, quality=92)
    t0 = time.time()
    reply = call_vision_llm(
        cfg,
        "What two capital letters are inside the blue square? Reply with just the two letters.",
        [img_b64],
        timeout=60,
        max_tokens=2048,
    )
    ms = int((time.time() - t0) * 1000)
    return {"ok": True, "latency_ms": ms, "reply": reply[:120]}


# ---------------- Image Annotation & Cropping Helpers ----------------

def _get_font(size: int = 18):
    for name in ("arial.ttf", "DejaVuSans.ttf", "msyh.ttc"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _annotate_page(page_img: Image.Image, page_idx: int, measures: list[Measure],
                   boxes: list[MeasureBox | None]) -> Image.Image:
    im = page_img.convert("RGB").copy()
    draw = ImageDraw.Draw(im)
    font = _get_font(20)
    for m in measures:
        if m.page != page_idx or m.index >= len(boxes):
            continue
        b = boxes[m.index]
        if not b:
            continue
        label = f"M{m.index + 1}"
        tx = max(2, int(b.left) + 2)
        ty = max(2, int(b.top) - 24)
        draw.rectangle([tx - 2, ty - 1, tx + len(label) * 12 + 4, ty + 22], fill=(255, 245, 245))
        draw.text((tx, ty), label, fill=(220, 20, 40), font=font)
    return im


def _crop_measure_with_header(page_img: Image.Image, box: MeasureBox,
                              all_page_boxes: list[MeasureBox], label: str) -> Image.Image:
    """Crop a single measure with generous padding and stitch its system's clef/key header on the left."""
    W, H = page_img.size
    pad_top = 68
    pad_bot = 68
    pad_x = 24
    y0 = max(0, int(box.top) - pad_top)
    y1 = min(H, int(box.bottom) + pad_bot)
    x0 = max(0, int(box.left) - pad_x)
    x1 = min(W, int(box.right) + pad_x)
    meas_crop = page_img.crop((x0, y0, x1, y1)).convert("RGB")

    # Find left-most measure of the same system to grab clef + key signature
    sys_boxes = [b for b in all_page_boxes if b and b.system == box.system]
    header_crop = None
    if sys_boxes:
        leftmost = min(sys_boxes, key=lambda b: b.left)
        if leftmost.left < box.left - 30:
            hx0 = max(0, int(leftmost.left) - 18)
            hx1 = min(W, int(leftmost.left) + 125)
            header_crop = page_img.crop((hx0, y0, hx1, y1)).convert("RGB")

    banner_h = 30
    total_w = meas_crop.width + (header_crop.width + 8 if header_crop else 0)
    canvas = Image.new("RGB", (total_w, meas_crop.height + banner_h), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, 0, total_w, banner_h], fill=(242, 245, 255))
    draw.text((8, 6), label, fill=(20, 40, 120), font=_get_font(16))

    cx = 0
    if header_crop is not None:
        canvas.paste(header_crop, (0, banner_h))
        cx = header_crop.width
        draw.rectangle([cx, banner_h, cx + 8, canvas.height], fill=(230, 234, 245))
        draw.line([(cx + 4, banner_h), (cx + 4, canvas.height)], fill=(120, 140, 200), width=2)
        cx += 8
    canvas.paste(meas_crop, (cx, banner_h))
    return canvas


def _snap_frac(val) -> Fraction | None:
    try:
        if isinstance(val, str) and "/" in val:
            a, b = val.split("/", 1)
            f = Fraction(int(a.strip()), int(b.strip()))
        else:
            f = Fraction(float(val)).limit_denominator(24)
        # Snap near standard musical denominators (1,2,3,4,6,8,12,16)
        best = min((Fraction(round(float(f) * d), d) for d in (1, 2, 3, 4, 6, 8, 12, 16)),
                   key=lambda cand: abs(float(cand - f)))
        return best if abs(float(best - f)) < 0.03 else f
    except Exception:
        return None


def _parse_pitch_str(s: str) -> tuple[str, int, int, int] | None:
    m = NOTE_RE.match(s.strip())
    if not m:
        return None
    step = m.group(1).upper()
    acc = m.group(2) or ""
    octv = int(m.group(3))
    alter = {"": 0, "#": 1, "##": 2, "b": -1, "bb": -2}.get(acc, 0)
    midi = 12 * (octv + 1) + STEP_SEMI[step] + alter
    if not (21 <= midi <= 108):
        return None
    return step, alter, octv, midi


def _format_measure_for_prompt(m: Measure) -> str:
    parts = []
    for staff in (1, 2):
        hand = "RH(S1)" if staff == 1 else "LH(S2)"
        groups: dict[tuple[Fraction, str], list[Note]] = {}
        for n in m.notes:
            if n.staff == staff and not n.grace:
                groups.setdefault((n.onset, n.voice), []).append(n)
        if not groups:
            parts.append(f"  {hand}: EMPTY")
            continue
        items = []
        for (on, v), ns in sorted(groups.items()):
            pitches = [x.name() for x in ns]
            d = ns[0].dur
            tie = "~" if any(x.tie_start for x in ns) else ""
            items.append(f"{'+'.join(pitches)}({d}){tie}@{on}[v{v}]")
        parts.append(f"  {hand}: " + ", ".join(items))
    return "\n".join(parts)


# ---------------- Stage 1: Global Metadata Review ----------------

def review_global_metadata(
    cfg: dict,
    page_images: list[Path],
    measures: list[Measure],
    boxes: list[MeasureBox | None],
) -> dict:
    """Use the VLM to verify tempo, key, 8va/8vb spans, and repeats across pages."""
    if not page_images or not measures:
        return {"applied": [], "calls": 0}

    loaded = [Image.open(p).convert("RGB") for p in page_images]
    imgs_payload: list[tuple[str, str]] = []

    # High-res top crop of page 1 for exact tempo & initial attributes
    p0 = loaded[0]
    top_crop = p0.crop((0, 0, p0.width, int(p0.height * 0.34)))
    imgs_payload.append(_img_to_b64_jpeg(top_crop, max_width=1400, quality=90))

    # Annotated full pages (up to 6 pages per call; chunk if longer)
    for pi, im in enumerate(loaded[:6]):
        ann = _annotate_page(im, pi, measures, boxes)
        imgs_payload.append(_img_to_b64_jpeg(ann, max_width=1150, quality=82))

    system = (
        "You are an expert piano sheet music engraver and OMR auditor. "
        "Every measure in the full-page images has a red label M1, M2, ... above its top-left corner. "
        "Reply ONLY with valid JSON, no extra explanation."
    )
    prompt = f"""Inspect Image 1 (zoomed top of Page 1) and Images 2..{len(imgs_payload)} (full pages labeled M1..M{len(measures)}).
Extract ONLY what is explicitly printed on the score:
1. "tempo": integer quarter-note BPM if printed (e.g. ♩=50 -> 50, ♩=130 -> 130). null if not printed.
2. "time_signature": [beats, beat_type] printed at M1 (e.g. [4, 4] or [2, 4]). null if unclear.
3. "key_fifths": integer sharps (+1..+7) or flats (-1..-7) or 0 printed at M1. null if unclear.
4. "octave_shifts": list of ALL printed 8va / 8vb / 15ma dotted lines:
   each item: {{"staff": 1 or 2, "type": "8va" or "8vb", "start_measure": int (1-based M#), "start_beat": float (1.0 = beat 1), "end_measure": int (1-based M#), "end_beat": float (inclusive end beat of that measure)}}.
   Be very careful to check for 8va above treble staff (staff 1) and 8vb below bass staff (staff 2), including "(8)------" continuations onto next systems!
5. "repeats": list of explicit repeat barlines if any:
   each item: {{"type": "forward" or "backward", "measure": int (1-based M#)}}.

Return strict JSON:
{{
  "tempo": 70,
  "time_signature": [4, 4],
  "key_fifths": 0,
  "octave_shifts": [],
  "repeats": []
}}"""

    raw = call_vision_llm(cfg, prompt, imgs_payload, system=system, timeout=240, max_tokens=24576)
    data = _extract_json(raw)
    applied: list[str] = []

    # 1. Tempo
    tempo = data.get("tempo")
    if isinstance(tempo, (int, float)) and 25 <= tempo <= 260:
        measures[0].directions = [d for d in measures[0].directions if d.kind != "tempo"]
        measures[0].directions.insert(0, Direction("tempo", Fraction(0), 1, float(tempo)))
        applied.append(f"AI核对速度: ♩={int(round(tempo))}")

    # 2. Octave shifts: only replace if VLM actually found spans (never wipe valid visual detections with [])
    octs = data.get("octave_shifts")
    if isinstance(octs, list) and len(octs) > 0:
        valid_octs = []
        for item in octs:
            try:
                staff = int(item["staff"])
                typ = str(item["type"]).lower()
                sm = int(item["start_measure"]) - 1
                em = int(item["end_measure"]) - 1
                sb = max(0.0, float(item.get("start_beat", 1.0)) - 1.0)
                eb = float(item.get("end_beat", measures[em].beats))
                if staff in (1, 2) and typ in ("8va", "8vb", "15ma", "15mb") and 0 <= sm <= em < len(measures):
                    valid_octs.append((staff, typ, sm, sb, em, eb))
            except Exception:
                continue
        if valid_octs:
            for m in measures:
                m.directions = [d for d in m.directions if d.kind != "octave"]
            for staff, typ, sm, sb, em, eb in valid_octs:
                size = 15 if "15" in typ else 8
                direction_type = "down" if typ in ("8va", "15ma") else "up"
                s_q = Fraction(round(sb * 4), 4)
                e_q = min(measures[em].nominal, Fraction(round(eb * 4), 4))
                measures[sm].directions.append(Direction("octave", s_q, staff, (direction_type, size)))
                measures[em].directions.append(Direction("octave", e_q, staff, ("stop", size)))
                applied.append(f"AI核对八度: S{staff} {typ} M{sm+1}–M{em+1}")

    # 3. Repeats (add any missed repeat barlines)
    reps = data.get("repeats")
    if isinstance(reps, list):
        for r in reps:
            try:
                mi = int(r["measure"]) - 1
                rtype = str(r["type"]).lower()
                if 0 <= mi < len(measures):
                    if rtype == "forward" and not measures[mi].repeat_forward:
                        measures[mi].repeat_forward = True
                        applied.append(f"AI补全反复起点: M{mi+1}")
                    elif rtype == "backward" and not measures[mi].repeat_backward:
                        measures[mi].repeat_backward = True
                        applied.append(f"AI补全反复终点: M{mi+1}")
            except Exception:
                continue

    return {"applied": applied, "calls": 1, "raw": data}


# ---------------- Stage 2: Suspect Measure Adjudication ----------------

def _format_notes_list(notes: list[Note], staff: int) -> str:
    groups: dict[tuple[Fraction, str], list[Note]] = {}
    for n in notes:
        if n.staff == staff and not n.grace:
            groups.setdefault((n.onset, n.voice), []).append(n)
    if not groups:
        return "EMPTY"
    items = []
    for (on, v), ns in sorted(groups.items()):
        pitches = [x.name() for x in ns]
        d = ns[0].dur
        tie = "~" if any(x.tie_start for x in ns) else ""
        items.append(f"{'+'.join(pitches)}({d}){tie}@{on}[v{v}]")
    return ", ".join(items)


def review_suspect_measures(
    cfg: dict,
    page_images: list[Path],
    measures: list[Measure],
    boxes: list[MeasureBox | None],
    homr_notes_by_measure: dict[int, str] | None = None,
    dual_candidates: dict[int, dict] | None = None,
    thorough: bool = False,
    progress: Progress | None = None,
) -> dict:
    """Crop suspect measures (with clef/key header) and let VLM adjudicate.

    Uses Hallucination-Proof Judge Mode:
      - When dual candidates (Option A = Audiveris, Option B = homr) exist and at least
        one is rhythmically valid for a hand, the VLM acts as a visual judge choosing "A" or "B"
        (preventing free-hand pitch hallucinations!).
      - Only when NEITHER engine is valid for a hand (broken rhythm or empty staff) may the
        VLM supply custom notes (still strictly checked by our rhythm & pitch safety gate).
    """
    progress = progress or (lambda f, msg: None)
    homr_notes_by_measure = homr_notes_by_measure or {}
    dual_candidates = dual_candidates or {}

    targets: list[int] = []
    for m in measures:
        if m.index >= len(boxes) or boxes[m.index] is None:
            continue
        if thorough or m.flags:
            targets.append(m.index)

    if not targets:
        return {"checked": 0, "fixed": 0, "calls": 0, "errors": [], "notes": []}

    loaded = [Image.open(p).convert("RGB") for p in page_images]
    page_boxes: dict[int, list[MeasureBox]] = {}
    for m in measures:
        if m.index < len(boxes) and boxes[m.index] is not None:
            page_boxes.setdefault(m.page, []).append(boxes[m.index])

    batch_size = 2
    total_batches = (len(targets) + batch_size - 1) // batch_size
    checked = 0
    fixed = 0
    calls = 0
    errors: list[str] = []
    log_notes: list[str] = []

    system = (
        "You are an expert piano sheet music visual judge auditing TWO OMR engines (Option A = Audiveris, Option B = homr). "
        "Each measure image shows the system's clef & key signature on the left of the blue divider, and the measure on the right.\n"
        "CRITICAL RULES:\n"
        "- Small digits (1, 2, 3, 4, 5) above/below notes are FINGERINGS, NOT noteheads and NOT tuplets!\n"
        "- Compare Option A vs Option B carefully against the image: count the exact number of noteheads in chords, "
        "check whether melody moves UP or DOWN, check ties, dots, rests, and accidentals.\n"
        "- Whenever Option A or Option B matches the image for a hand, PICK 'A' or 'B' — do NOT rewrite notes from scratch!\n"
        "- ONLY use custom notes if a hand is marked [BROKEN/EMPTY] and NEITHER A nor B is valid.\n"
        "- Reply ONLY with strict JSON."
    )

    for bi in range(total_batches):
        batch = targets[bi * batch_size : (bi + 1) * batch_size]
        progress(0.25 + 0.70 * bi / max(total_batches, 1),
                 f"AI 正在精查疑难小节（第 {bi + 1}/{total_batches} 批，共 {len(targets)} 个小节）")

        imgs_payload: list[tuple[str, str]] = []
        desc_lines: list[str] = []
        batch_meta: dict[int, dict] = {}

        for idx_in_batch, mi in enumerate(batch, start=1):
            m = measures[mi]
            b = boxes[mi]
            allow_short = (mi == 0) or (mi == len(measures) - 1)
            kname = FIFTHS_NAMES.get(m.fifths, f"{m.fifths:+d}")
            lbl = f"Image {idx_in_batch} = M{mi+1} | Time {m.beats}/{m.beat_type} ({float(m.nominal)}q) | Key: {kname}"
            crop = _crop_measure_with_header(loaded[m.page], b, page_boxes.get(m.page, []), lbl)
            imgs_payload.append(_img_to_b64_jpeg(crop, max_width=1000, quality=90))

            cand = dual_candidates.get(mi)
            block = [f"### Measure M{mi+1} (Image {idx_in_batch}) — Time {m.beats}/{m.beat_type} ({float(m.nominal)}q), Key: {kname}"]
            meta_hands: dict[int, dict] = {}

            for staff_num, hand in ((1, "RH(s1)"), (2, "LH(s2)")):
                cur_str = _format_notes_list(m.notes, staff_num)
                cur_ok = _staff_is_valid(m, staff_num, allow_short)
                if cand:
                    aud_ns = [n for n in cand.get("aud", []) if n.staff == staff_num]
                    hm_ns = [n for n in cand.get("homr", []) if n.staff == staff_num]
                    aud_str = _format_notes_list(aud_ns, staff_num)
                    hm_str = _format_notes_list(hm_ns, staff_num)
                    aud_m_tmp = Measure(index=mi, number=m.number, page=m.page, beats=m.beats, beat_type=m.beat_type, notes=aud_ns)
                    hm_m_tmp = Measure(index=mi, number=m.number, page=m.page, beats=m.beats, beat_type=m.beat_type, notes=hm_ns)
                    aud_ok = _staff_is_valid(aud_m_tmp, staff_num, allow_short)
                    hm_ok = _staff_is_valid(hm_m_tmp, staff_num, allow_short)
                    meta_hands[staff_num] = {"aud": aud_ns, "homr": hm_ns, "aud_ok": aud_ok, "hm_ok": hm_ok, "cur_str": cur_str}
                    if aud_str == hm_str and cur_ok:
                        block.append(f"  {hand} [BOTH AGREE]: {cur_str}")
                    else:
                        tag = "" if (aud_ok or hm_ok) else " [BROKEN/EMPTY - custom allowed]"
                        block.append(f"  {hand}{tag}:")
                        block.append(f"    Option A (Audiveris{' OK' if aud_ok else ' invalid'}): {aud_str}")
                        block.append(f"    Option B (homr{' OK' if hm_ok else ' invalid'}):      {hm_str}")
                else:
                    tag = "" if cur_ok else " [BROKEN/EMPTY - custom allowed]"
                    meta_hands[staff_num] = {"aud": None, "homr": None, "aud_ok": cur_ok, "hm_ok": False, "cur_str": cur_str}
                    block.append(f"  {hand}{tag}: Current={cur_str}")
                    if mi in homr_notes_by_measure:
                        block.append(f"    homr ref: {homr_notes_by_measure[mi]}")
            batch_meta[mi] = meta_hands
            desc_lines.append("\n".join(block))

        prompt = (
            "Visually inspect each measure image and choose the better option ('A', 'B', or 'keep') for each hand.\n\n"
            + "\n\n".join(desc_lines)
            + """

Return strict JSON ONLY:
{
  "measures": [
    {
      "measure": 1,
      "s1_choice": "B",
      "s2_choice": "B",
      "reason": "简短中文说明（如：左手下方5是指法不是低音A2，选B）",
      "s1_custom": [],
      "s2_custom": []
    }
  ]
}
Rules:
- s1_choice / s2_choice must be one of: "A", "B", "keep", or "custom" (use "custom" ONLY if the hand is tagged [BROKEN/EMPTY]).
- If "custom", fill s1_custom / s2_custom with [{"onset": 0, "dur": 1, "pitches": ["C4"], "voice": "1"}] (or {"onset": 0, "dur": 4, "rest": true}).
- If a hand says [BOTH AGREE], set its choice to "keep"."""
        )

        try:
            raw = call_vision_llm(cfg, prompt, imgs_payload, system=system, timeout=240, max_tokens=24576)
            calls += 1
            data = _extract_json(raw)
        except Exception as exc:
            err_msg = f"第 {bi+1} 批复查出错: {exc}"
            errors.append(err_msg)
            log_notes.append(err_msg)
            continue

        for item in data.get("measures", []):
            try:
                mi = int(item["measure"]) - 1
            except Exception:
                continue
            if mi not in batch:
                continue
            m = measures[mi]
            checked += 1
            allow_short = (mi == 0) or (mi == len(measures) - 1)
            meta_hands = batch_meta[mi]
            changed_any = False

            for c_key, custom_key, staff_num in (("s1_choice", "s1_custom", 1), ("s2_choice", "s2_custom", 2)):
                choice = str(item.get(c_key) or "keep").strip().upper()
                hinfo = meta_hands[staff_num]
                new_notes: list[Note] | None = None

                if choice == "A" and hinfo["aud"] is not None:
                    cand_str = _format_notes_list(hinfo["aud"], staff_num)
                    if cand_str != hinfo["cur_str"] and (hinfo["aud_ok"] or not _staff_is_valid(m, staff_num, allow_short)):
                        new_notes = [copy.deepcopy(n) for n in hinfo["aud"]]
                elif choice == "B" and hinfo["homr"] is not None:
                    cand_str = _format_notes_list(hinfo["homr"], staff_num)
                    if cand_str != hinfo["cur_str"] and (hinfo["hm_ok"] or not _staff_is_valid(m, staff_num, allow_short)):
                        new_notes = [copy.deepcopy(n) for n in hinfo["homr"]]
                elif choice == "CUSTOM" and not (hinfo["aud_ok"] or hinfo["hm_ok"]):
                    events = item.get(custom_key)
                    if isinstance(events, list) and events:
                        built = _build_notes_from_json(events, staff_num, m)
                        if built:
                            trial = copy.deepcopy(m)
                            trial.notes = [n for n in trial.notes if n.staff != staff_num] + built
                            if _staff_is_valid(trial, staff_num, allow_short) or not _staff_is_valid(m, staff_num, allow_short):
                                new_notes = built

                if new_notes is not None:
                    m.notes = [n for n in m.notes if n.staff != staff_num] + new_notes
                    changed_any = True

            valid, _ = measure_status(m, allow_short=allow_short)
            if changed_any:
                fixed += 1
                m.flags = [] if valid else ["rhythm"]
                m.source = "ai-fixed"
                reason = str(item.get("reason") or "已按视觉核对切换更优引擎结果").strip()
                log_notes.append(f"M{mi+1}: {reason}")
            else:
                # VLM confirmed the currently selected reading matches the image!
                m.flags = [f for f in m.flags if f not in ("disagree", "homr-diff", "weak")]
                if not m.flags:
                    m.source = "ai-ok"

    return {"checked": checked, "fixed": fixed, "calls": calls, "errors": errors, "notes": log_notes}


def review_single_measure(
    cfg: dict,
    page_images: list[Path],
    measures: list[Measure],
    boxes: list[MeasureBox | None],
    mi: int,
    dual_candidates: dict[int, dict] | None = None,
    user_hint: str = "",
) -> dict:
    """Deep high-res AI review focused strictly on a single user-selected measure."""
    if mi < 0 or mi >= len(measures):
        raise ValueError("小节编号超出范围")
    if mi >= len(boxes) or boxes[mi] is None:
        raise ValueError("该小节缺少谱面坐标，无法裁剪原图进行 AI 复查")

    m = measures[mi]
    b = boxes[mi]
    allow_short = (mi == 0) or (mi == len(measures) - 1)
    dual_candidates = dual_candidates or {}

    page_img = Image.open(page_images[m.page]).convert("RGB")
    page_boxes = [boxes[x.index] for x in measures if x.page == m.page and x.index < len(boxes) and boxes[x.index] is not None]
    kname = FIFTHS_NAMES.get(m.fifths, f"{m.fifths:+d}")
    lbl = f"M{mi+1} (Deep Audit) | Time {m.beats}/{m.beat_type} ({float(m.nominal)}q) | Key: {kname}"
    crop = _crop_measure_with_header(page_img, b, page_boxes, lbl)
    img_payload = _img_to_b64_jpeg(crop, max_width=1400, quality=94)

    cand = dual_candidates.get(mi)
    desc_lines = [
        f"### Target Measure M{mi+1} — Time {m.beats}/{m.beat_type} ({float(m.nominal)} quarter beats), Key: {kname}"
    ]
    meta_hands: dict[int, dict] = {}
    for staff_num, hand in ((1, "RH(s1)"), (2, "LH(s2)")):
        cur_str = _format_notes_list(m.notes, staff_num)
        cur_ok = _staff_is_valid(m, staff_num, allow_short)
        aud_ns = [n for n in cand.get("aud", []) if n.staff == staff_num] if cand else None
        hm_ns = [n for n in cand.get("homr", []) if n.staff == staff_num] if cand else None
        aud_ok = _staff_is_valid(Measure(mi, m.number, m.page, m.beats, m.beat_type, notes=aud_ns), staff_num, allow_short) if aud_ns else False
        hm_ok = _staff_is_valid(Measure(mi, m.number, m.page, m.beats, m.beat_type, notes=hm_ns), staff_num, allow_short) if hm_ns else False
        meta_hands[staff_num] = {"aud": aud_ns, "homr": hm_ns, "aud_ok": aud_ok, "hm_ok": hm_ok, "cur_str": cur_str, "cur_ok": cur_ok}

        desc_lines.append(f"  {hand} Current playing: {cur_str}")
        if aud_ns is not None and hm_ns is not None:
            desc_lines.append(f"    Option A (Audiveris{' OK' if aud_ok else ' invalid'}): {_format_notes_list(aud_ns, staff_num)}")
            desc_lines.append(f"    Option B (homr{' OK' if hm_ok else ' invalid'}):      {_format_notes_list(hm_ns, staff_num)}")

    if user_hint.strip():
        desc_lines.append(f"\nUser listening feedback (IMPORTANT clue): {user_hint.strip()}")

    system = (
        "You are an expert piano sheet music auditor performing a careful single-measure deep check. "
        "The user specifically selected this measure because they want you to verify or fix it against the high-res image "
        "(clef and key signature are stitched on the left of the blue divider).\n"
        "CRITICAL RULES:\n"
        "- Ignore small fingering digits (1, 2, 3, 4, 5), pedal marks (Ped.), dynamics, and chord letters (Am/F/G).\n"
        "- Respect the clef (treble G2 vs bass F4 — watch for bass staff switching to treble clef!) and key signature.\n"
        "- If Option A or Option B already matches the image exactly for a hand, pick 'A' or 'B' (or 'keep' if Current is right).\n"
        "- If Current, A, and B ALL have an error visible in the image (e.g. wrong pitch, missing chord tone, wrong dot/rhythm, extra fingering note), "
        "choose 'custom' for that hand and provide the exact corrected notes whose durations sum strictly to the measure length.\n"
        "- Write sounding written pitch BEFORE 8va/8vb with explicit accidental (e.g. 'Bb3', 'F#4', 'C5').\n"
        "- Reply ONLY with strict JSON."
    )

    prompt = (
        "\n".join(desc_lines)
        + """

Inspect BOTH hands carefully note-by-note against the image, and return strict JSON:
{
  "s1_choice": "keep",
  "s2_choice": "keep",
  "s1_custom": [],
  "s2_custom": [],
  "reason": "用简明中文说明检查结果：如果没问题请写明左右手核对无误；如有修正请说明改了哪只手、什么音。"
}
Schema notes:
- s1_choice / s2_choice: one of "keep", "A", "B", "custom".
- For "custom", list events as [{"onset": 0, "dur": 0.5, "pitches": ["E5"], "voice": "1", "tie_start": false, "tie_stop": false}] (or {"onset": 0, "dur": 4, "rest": true}).
- onset and dur are in QUARTER-NOTE beats (quarter=1, half=2, whole=4, eighth=0.5, 16th=0.25, dotted quarter=1.5, dotted eighth=0.75, triplet eighth="1/3")."""
    )

    raw = call_vision_llm(cfg, prompt, [img_payload], system=system, timeout=240, max_tokens=24576)
    data = _extract_json(raw)

    changed_hands: list[str] = []
    rejected_notes: list[str] = []

    for c_key, custom_key, staff_num, hand_label in (
        ("s1_choice", "s1_custom", 1, "右手"),
        ("s2_choice", "s2_custom", 2, "左手"),
    ):
        choice = str(data.get(c_key) or "keep").strip().upper()
        hinfo = meta_hands[staff_num]
        new_notes: list[Note] | None = None

        if choice == "A" and hinfo["aud"] is not None:
            if _format_notes_list(hinfo["aud"], staff_num) != hinfo["cur_str"]:
                new_notes = [copy.deepcopy(n) for n in hinfo["aud"]]
        elif choice == "B" and hinfo["homr"] is not None:
            if _format_notes_list(hinfo["homr"], staff_num) != hinfo["cur_str"]:
                new_notes = [copy.deepcopy(n) for n in hinfo["homr"]]
        elif choice == "CUSTOM":
            events = data.get(custom_key)
            if isinstance(events, list) and events:
                built = _build_notes_from_json(events, staff_num, m)
                if built:
                    trial = copy.deepcopy(m)
                    trial.notes = [n for n in trial.notes if n.staff != staff_num] + built
                    if _staff_is_valid(trial, staff_num, allow_short) or not hinfo["cur_ok"]:
                        if _format_notes_list(built, staff_num) != hinfo["cur_str"]:
                            new_notes = built
                    else:
                        rejected_notes.append(f"{hand_label}自定义方案未通过拍子校验，已保留原音符")
                else:
                    rejected_notes.append(f"{hand_label}自定义音符格式异常，已保留原音符")

        if new_notes is not None:
            m.notes = [n for n in m.notes if n.staff != staff_num] + new_notes
            changed_hands.append(hand_label)

    valid, _ = measure_status(m, allow_short=allow_short)
    reason = str(data.get("reason") or "").strip()
    if rejected_notes:
        reason = (reason + "；" if reason else "") + "；".join(rejected_notes)

    if changed_hands:
        m.flags = [] if valid else ["rhythm"]
        m.source = "ai-fixed"
    else:
        m.flags = [f for f in m.flags if f not in ("disagree", "homr-diff", "weak")]
        if not m.flags:
            m.source = "ai-ok"

    return {
        "measure": mi + 1,
        "changed": bool(changed_hands),
        "changed_hands": changed_hands,
        "reason": reason or ("AI 已核对无误" if not changed_hands else f"已修正{'、'.join(changed_hands)}"),
        "valid": valid,
    }


def _staff_is_valid(m: Measure, staff: int, allow_short: bool) -> bool:
    lengths = {k: v for k, v in m.voice_lengths().items() if k[0] == staff}
    if not lengths:
        return False
    if all(L == m.nominal for L in lengths.values()):
        return True
    return allow_short and len(set(lengths.values())) == 1 and next(iter(lengths.values())) < m.nominal


def _build_notes_from_json(events: list[dict], staff: int, m: Measure) -> list[Note]:
    out: list[Note] = []
    default_voice = "1" if staff == 1 else "5"
    nominal_f = float(m.nominal) or 4.0
    for ev in events:
        onset = _snap_frac(ev.get("onset"))
        dur = _snap_frac(ev.get("dur"))
        if onset is None or dur is None or onset < 0 or dur <= 0:
            return []
        voice = str(ev.get("voice") or default_voice)
        # Estimate horizontal x proportional to onset inside the measure for cursor alignment
        est_x = (m.width * (0.08 + 0.84 * min(1.0, float(onset) / nominal_f))) if m.width else None
        if ev.get("rest"):
            out.append(Note(staff=staff, voice=voice, onset=onset, dur=dur, midi=None,
                            rest=True, x=est_x))
            continue
        pitches = ev.get("pitches") or []
        if isinstance(pitches, str):
            pitches = [pitches]
        if not pitches:
            continue
        t_start = bool(ev.get("tie_start", False))
        t_stop = bool(ev.get("tie_stop", False))
        stacc = bool(ev.get("staccato", False))
        for pi, ps in enumerate(pitches):
            parsed = _parse_pitch_str(str(ps))
            if not parsed:
                return []
            step, alter, octv, midi = parsed
            out.append(Note(
                staff=staff, voice=voice, onset=onset, dur=dur, midi=midi,
                step=step, alter=alter, octave=octv, rest=False, chord=(pi > 0),
                tie_start=t_start, tie_stop=t_stop, staccato=stacc, x=est_x,
            ))
    return out
