"""End-to-end recognition pipeline for one piece (one or more page images).

Four-layer accuracy pipeline:
  1. Image preprocessing (light-watermark suppression, multi-scale upscaling)
  2. Dual local OMR engines in parallel: Audiveris (3 scales) + homr (UNet+TrOMR)
  3. Per-hand dual-engine ensemble + RapidOCR tempo + visual 8va/8vb tracking
  4. Optional Vision LLM expert review (global metadata + suspect measure adjudication)

Saves work/state.json so any previously recognized song can run AI review
on demand in seconds without re-running local OMR engines.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from PIL import Image

from .ai_review import review_global_metadata, review_single_measure, review_suspect_measures
from .audiveris import run_audiveris
from .ensemble import combine_page, load_variant
from .homr_engine import run_homr
from .layout import boxes_from_dict, boxes_to_dict
from .mxl import Measure, Score, dump, measures_from_dict, measures_to_dict, notes_from_dict, notes_to_dict
from .playback import build_playback
from .postfix import postfix_score
from .preprocess import VARIANTS, estimate_interline, load_gray, prepare_variant
from .visual_meta import apply_visual_metadata

Progress = Callable[[float, str], None]


def _save_state(work: Path, page_info: list[dict], measures: list[Measure],
                boxes: list, homr_notes: dict[int, str], meta_notes: list[str],
                dual_candidates: dict[int, dict] | None = None) -> None:
    dc_ser = {}
    for k, v in (dual_candidates or {}).items():
        dc_ser[str(k)] = {
            "aud": notes_to_dict(v.get("aud", [])),
            "homr": notes_to_dict(v.get("homr", [])),
        }
    state = {
        "pages": page_info,
        "measures": measures_to_dict(measures),
        "boxes": boxes_to_dict(boxes),
        "homr_notes": {str(k): v for k, v in homr_notes.items()},
        "dual_candidates": dc_ser,
        "meta_notes": meta_notes,
    }
    (work / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _load_state(work: Path) -> dict | None:
    p = work / "state.json"
    if not p.exists():
        return None
    raw = json.loads(p.read_text(encoding="utf-8"))
    raw["measures"] = measures_from_dict(raw["measures"])
    raw["boxes"] = boxes_from_dict(raw["boxes"])
    raw["homr_notes"] = {int(k): v for k, v in raw.get("homr_notes", {}).items()}
    dc = {}
    for k, v in raw.get("dual_candidates", {}).items():
        dc[int(k)] = {
            "aud": notes_from_dict(v.get("aud", [])),
            "homr": notes_from_dict(v.get("homr", [])),
        }
    raw["dual_candidates"] = dc
    return raw


def _build_result(page_info: list[dict], measures: list[Measure], boxes: list,
                  elapsed: float, extra_notes: list[str], ai_info: dict | None = None) -> dict:
    pb = build_playback(measures, boxes)
    flagged = [m.index for m in measures if m.flags]
    consensus = sum(1 for m in measures if m.source == "consensus")
    ai_fixed = sum(1 for m in measures if m.source == "ai-fixed")
    return {
        "pages": page_info,
        "playback": pb,
        "summary": {
            "measures": len(measures),
            "flagged": flagged,
            "consensus": consensus,
            "ai_fixed": ai_fixed,
            "notes": len(pb["notes"]),
            "seconds": round(elapsed, 1),
            "postfix": extra_notes,
            "ai_info": ai_info,
        },
    }


def recognize(
    images: list[Path],
    work: Path,
    progress: Progress | None = None,
    variants=VARIANTS,
    reuse: bool = False,
    settings: dict | None = None,
) -> dict:
    progress = progress or (lambda f, msg: None)
    work.mkdir(parents=True, exist_ok=True)
    t_start = time.time()
    cfg = settings or {}
    use_homr = bool(cfg.get("use_homr", True))
    ai_on = bool(cfg.get("ai_enabled") and cfg.get("api_key"))

    # 1. Prepare image variants
    progress(0.02, "正在分析与清理图片（去水印）")
    page_info = []
    jobs: dict[str, list[Path]] = {v[0]: [] for v in variants}
    scales: dict[tuple[str, int], float] = {}
    for pi, img in enumerate(images):
        gray = load_gray(img)
        _, inter = estimate_interline(gray)
        with Image.open(img) as im:
            page_info.append({"width": im.width, "height": im.height, "interline": inter})
        for vname, target, binz in variants:
            dst = work / vname / "img" / f"page{pi}.png"
            info = prepare_variant(img, dst, target, binz, interline=inter)
            scales[(vname, pi)] = info["scale"]
            jobs[vname].append(dst)

    # 2. Run Audiveris (3 scales) + homr (deep learning) in parallel
    total_engines = len(variants) + (1 if use_homr else 0)
    progress(0.08, "正在运行本地双引擎识别（Audiveris + homr AI模型）...")
    aud_results: dict[str, list] = {}
    homr_results: list[tuple[Path, Path | None]] = [(p, None) for p in images]
    done = [0]

    def run_aud(vname):
        out = work / vname / "out"
        if reuse and all((out / f"page{pi}.mxl").exists() for pi in range(len(images))):
            res = [(p, out / f"page{pi}.mxl", out / f"page{pi}.omr") for pi, p in enumerate(jobs[vname])]
        else:
            res = run_audiveris(jobs[vname], out, timeout=600 * max(1, len(images)))
        done[0] += 1
        progress(0.08 + 0.62 * done[0] / total_engines,
                 f"本地双引擎识别中（已完成 {done[0]}/{total_engines} 路）")
        return vname, res

    def run_hm():
        out = work / "homr"
        if reuse and all((out / f"homr_p{pi}.musicxml").exists() for pi in range(len(images))):
            res = [(p, out / f"homr_p{pi}.musicxml") for pi, p in enumerate(images)]
        else:
            res = run_homr(images, out, timeout=600 * max(1, len(images)))
        done[0] += 1
        progress(0.08 + 0.62 * done[0] / total_engines,
                 f"本地双引擎识别中（已完成 {done[0]}/{total_engines} 路，homr 深度学习完成）")
        return res

    with ThreadPoolExecutor(total_engines) as ex:
        aud_futs = [ex.submit(run_aud, v[0]) for v in variants]
        hm_fut = ex.submit(run_hm) if use_homr else None
        for f in aud_futs:
            vname, res = f.result()
            aud_results[vname] = res
        if hm_fut is not None:
            try:
                homr_results = hm_fut.result()
            except Exception:
                homr_results = [(p, None) for p in images]

    # 3. Dual-engine combination page by page
    progress(0.74, "正在进行双引擎交叉比对与拍子校验")
    all_measures: list[Measure] = []
    all_boxes = []
    all_homr_notes: dict[int, str] = {}
    all_dual_cands: dict[int, dict] = {}
    report = []
    cur_time = (4, 4)
    for pi in range(len(images)):
        vrs = []
        for vname, _, _ in variants:
            img, mxl, omr = aud_results[vname][pi]
            if mxl is None:
                continue
            vr = load_variant(vname, scales[(vname, pi)], mxl, omr, page=pi, default_time=cur_time)
            if vr:
                vrs.append(vr)
        hm_xml = homr_results[pi][1] if pi < len(homr_results) else None
        hm_vr = (load_variant("homr", 1.0, hm_xml, None, page=pi, default_time=cur_time, engine="homr")
                 if hm_xml and hm_xml.exists() else None)

        pr = combine_page(vrs, is_first_page=(pi == 0), is_last_page=(pi == len(images) - 1), homr_variant=hm_vr)
        if pr.measures:
            cur_time = (pr.measures[-1].beats, pr.measures[-1].beat_type)
        base = len(all_measures)
        for m in pr.measures:
            m.index = len(all_measures)
            all_measures.append(m)
        all_boxes.extend(pr.boxes)
        for local_mi, txt in pr.homr_notes.items():
            all_homr_notes[base + local_mi] = txt
        for local_mi, cand in pr.dual_candidates.items():
            all_dual_cands[base + local_mi] = cand
        for r in pr.report:
            r["page"] = pi
            r["global"] = base + r.get("measure", 0)
        report.extend(pr.report)

    # 4. Offline visual metadata (RapidOCR tempo + visual 8va/8vb dashed lines)
    progress(0.80, "正在精校速度与高/低八度记号（8va/8vb）")
    v_notes = apply_visual_metadata(images, all_measures, all_boxes)
    p_notes = postfix_score(all_measures)
    meta_notes = v_notes + p_notes

    # Persist local dual-engine state BEFORE AI review so AI review can be run/re-run fast
    _save_state(work, page_info, all_measures, all_boxes, all_homr_notes, meta_notes, all_dual_cands)

    # 5. Optional Vision LLM Expert Review
    ai_info = None
    if ai_on:
        ai_info = _execute_ai_review(
            cfg, images, all_measures, all_boxes, all_homr_notes, all_dual_cands,
            progress=lambda f, msg: progress(0.82 + 0.14 * f, msg),
        )
        meta_notes = meta_notes + ai_info.get("notes", [])
        _save_state(work, page_info, all_measures, all_boxes, all_homr_notes, meta_notes, all_dual_cands)

    # 6. Build playback timeline
    progress(0.97, "正在生成钢琴演奏与光标轨道")
    result = _build_result(page_info, all_measures, all_boxes, time.time() - t_start, meta_notes, ai_info)
    (work / "dump.txt").write_text(dump(Score(measures=all_measures)), encoding="utf-8")
    (work / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    progress(1.0, "识别完成")
    return result


def _execute_ai_review(
    cfg: dict,
    images: list[Path],
    measures: list[Measure],
    boxes: list,
    homr_notes: dict[int, str],
    dual_candidates: dict[int, dict],
    progress: Progress,
) -> dict:
    t0 = time.time()
    all_notes: list[str] = []
    all_errors: list[str] = []
    total_calls = 0

    progress(0.05, "AI 正在全局核对速度、调号、8va/8vb 与反复记号...")
    try:
        g_res = review_global_metadata(cfg, images, measures, boxes)
        total_calls += g_res.get("calls", 0)
        all_notes.extend(g_res.get("applied", []))
    except Exception as exc:
        err = f"全局元信息复查出错: {exc}"
        all_errors.append(err)
        all_notes.append(err)

    thorough = cfg.get("review_mode") == "thorough"
    m_res = review_suspect_measures(
        cfg, images, measures, boxes,
        homr_notes_by_measure=homr_notes,
        dual_candidates=dual_candidates,
        thorough=thorough,
        progress=progress,
    )
    total_calls += m_res.get("calls", 0)
    all_errors.extend(m_res.get("errors", []))
    all_notes.extend(m_res.get("notes", []))

    return {
        "model": cfg.get("model", ""),
        "mode": cfg.get("review_mode", "smart"),
        "calls": total_calls,
        "checked": m_res.get("checked", 0),
        "fixed": m_res.get("fixed", 0),
        "errors": all_errors,
        "seconds": round(time.time() - t0, 1),
        "notes": all_notes,
    }


def run_ai_review_on_existing(
    images: list[Path],
    work: Path,
    cfg: dict,
    progress: Progress | None = None,
) -> dict:
    """Run ONLY Stage 4 (AI Vision Review) on an already-recognized song using work/state.json."""
    progress = progress or (lambda f, msg: None)
    if not (cfg.get("api_key") and cfg.get("model")):
        raise RuntimeError("请先在右上角「AI 设置」中填写 API Key 和视觉模型名称")

    st = _load_state(work)
    if st is None:
        raise RuntimeError("该曲目缺少双引擎中间缓存，请点「重新识别」生成后再试")

    t0 = time.time()
    measures = st["measures"]
    boxes = st["boxes"]
    homr_notes = st["homr_notes"]
    dual_cands = st.get("dual_candidates", {})
    page_info = st["pages"]
    meta_notes = list(st.get("meta_notes", []))

    ai_info = _execute_ai_review(cfg, images, measures, boxes, homr_notes, dual_cands, progress=progress)
    if ai_info["checked"] == 0 and ai_info["errors"] and not any(
        n.startswith("AI核对") or n.startswith("AI补全") for n in ai_info["notes"]
    ):
        raise RuntimeError(ai_info["errors"][0])

    combined_notes = meta_notes + ai_info.get("notes", [])
    _save_state(work, page_info, measures, boxes, homr_notes, combined_notes, dual_cands)

    progress(0.97, "正在更新钢琴演奏与光标")
    result = _build_result(page_info, measures, boxes, time.time() - t0, combined_notes, ai_info)
    (work / "dump.txt").write_text(dump(Score(measures=measures)), encoding="utf-8")
    progress(1.0, f"AI 复查完成（核查 {ai_info['checked']} 小节，修正 {ai_info['fixed']} 处）")
    return result


def run_ai_review_single_measure(
    images: list[Path],
    work: Path,
    mi: int,
    cfg: dict,
    user_hint: str = "",
) -> tuple[dict, dict]:
    """Run targeted AI vision review on a single measure and return (updated_result, single_report)."""
    if not (cfg.get("api_key") and cfg.get("model")):
        raise RuntimeError("请先在右上角「AI 设置」中填写 API Key 和视觉模型名称")

    st = _load_state(work)
    if st is None:
        raise RuntimeError("该曲目缺少双引擎缓存，请先点「重新识别」生成后再试")

    t0 = time.time()
    measures = st["measures"]
    boxes = st["boxes"]
    homr_notes = st["homr_notes"]
    dual_cands = st.get("dual_candidates", {})
    page_info = st["pages"]
    meta_notes = list(st.get("meta_notes", []))

    rep = review_single_measure(cfg, images, measures, boxes, mi, dual_cands, user_hint=user_hint)
    tag = f"单小节AI复查 M{mi+1}: {rep['reason']}"
    meta_notes.append(tag)
    _save_state(work, page_info, measures, boxes, homr_notes, meta_notes, dual_cands)

    ai_info = {
        "model": cfg.get("model", ""),
        "mode": "single",
        "calls": 1,
        "checked": 1,
        "fixed": 1 if rep["changed"] else 0,
        "errors": [],
        "seconds": round(time.time() - t0, 1),
        "notes": [tag],
    }
    result = _build_result(page_info, measures, boxes, time.time() - t0, meta_notes, ai_info)
    (work / "dump.txt").write_text(dump(Score(measures=measures)), encoding="utf-8")
    return result, rep
