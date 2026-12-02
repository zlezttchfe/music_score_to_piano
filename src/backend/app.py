"""乐谱识别 Web 服务。

- POST /api/transcribe: 上传图片 + 选择引擎，返回 MusicXML 路径
- GET  /outputs/<job>/score.musicxml: 静态返回
- GET  /: 前端 SPA
- GET  /static/*: 前端资源
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from omr import OmrError
from omr.audiveris import AudiverisEngine, save_audiveris_config

# 项目根目录（src/backend/app.py → projects/<name>/）
ROOT = Path(__file__).resolve().parents[2]
UPLOADS = ROOT / "uploads"
OUTPUTS = ROOT / "outputs"
FRONTEND = ROOT / "src" / "frontend"

UPLOADS.mkdir(exist_ok=True)
OUTPUTS.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("omr-app")

app = FastAPI(title="Music Score to Piano")


def _natural_key(name: str):
    """自然排序 key：page2 < page10，且数字部分按数值比较。"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _safe_job_id(job_id: str) -> str:
    """校验 job_id，防止路径穿越。"""
    if not re.fullmatch(r"[0-9A-Za-z_\-]+", job_id):
        raise HTTPException(400, "invalid job_id")
    return job_id


def _iso_from_job_id(job_id: str) -> str | None:
    """从 job_id 前缀恢复创建时间。"""
    first = job_id.split("_", 1)[0]
    if not first.isdigit():
        return None
    try:
        return datetime.fromtimestamp(int(first), tz=timezone.utc).isoformat()
    except Exception:  # noqa: BLE001
        return None


def _count_upload_pages(job_id: str) -> int:
    upload_dir = UPLOADS / job_id
    if not upload_dir.exists():
        return 0
    return len([p for p in upload_dir.iterdir() if p.is_file()])


def _read_metadata(job_id: str) -> dict:
    """读取或兼容生成历史记录元数据。"""
    job_output = OUTPUTS / job_id
    meta_path = job_output / "metadata.json"
    meta: dict = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            meta = {}

    musicxml_path = job_output / "score.musicxml"
    pages = int(meta.get("pages") or _count_upload_pages(job_id) or 0)
    filenames = meta.get("filenames") or []
    title = meta.get("title")
    if not title:
        title = filenames[0] if filenames else f"历史曲谱 {job_id}"

    created_at = meta.get("created_at") or _iso_from_job_id(job_id)
    return {
        "job_id": job_id,
        "title": title,
        "created_at": created_at,
        "pages": pages,
        "filenames": filenames,
        "playback_bpm": meta.get("playback_bpm"),
        "musicxml_url": f"/outputs/{job_id}/score.musicxml",
        "has_musicxml": musicxml_path.exists(),
        "has_midi": (job_output / "score.mid").exists(),
        "size": musicxml_path.stat().st_size if musicxml_path.exists() else 0,
    }


def _image_fingerprint(images: list[Path]) -> str:
    """Hash the uploaded image bytes in playback order."""
    pages = hashlib.sha256()
    for image in images:
        page = hashlib.sha256()
        with image.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                page.update(chunk)
        pages.update(page.digest())
    return pages.hexdigest()


def _matching_playback_bpm(job_id: str, page_count: int, fingerprint: str) -> int | None:
    for path in OUTPUTS.glob("*/metadata.json"):
        previous_job = path.parent.name
        if previous_job == job_id:
            continue
        try:
            metadata = json.loads(path.read_text(encoding="utf-8"))
            bpm = metadata.get("playback_bpm") if isinstance(metadata, dict) else None
            if not isinstance(bpm, int) or not 40 <= bpm <= 200:
                continue

            previous = metadata.get("image_fingerprint")
            if previous is None:
                # Older calibrated entries still have their original uploaded pages.
                images = sorted(
                    (p for p in (UPLOADS / previous_job).glob("page_*") if p.is_file()),
                    key=lambda p: _natural_key(p.name),
                )
                if len(images) != page_count:
                    continue
                previous = _image_fingerprint(images)
            if previous == fingerprint:
                return bpm
        except (OSError, ValueError):
            continue
    return None


def _write_metadata(
    job_id: str, filenames: list[str], *, fingerprint: str, playback_bpm: int | None
) -> None:
    """保存识别历史元数据。"""
    job_output = OUTPUTS / job_id
    title = filenames[0] if filenames else f"历史曲谱 {job_id}"
    payload = {
        "job_id": job_id,
        "title": title,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "pages": len(filenames),
        "filenames": filenames,
        "engine": "audiveris",
        "image_fingerprint": fingerprint,
        "playback_bpm": playback_bpm,
    }
    (job_output / "metadata.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _java_version() -> dict:
    """检测 Java 运行时版本。"""
    try:
        result = subprocess.run(
            ["java", "-version"],
            capture_output=True,
            text=True,
            timeout=8,
            encoding="utf-8",
            errors="replace",
        )
        output = (result.stderr or result.stdout or "").strip()
        first_line = output.splitlines()[0] if output else ""
        return {
            "ok": result.returncode == 0,
            "version": first_line,
            "details": output,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "version": "未检测到 Java", "details": str(exc)}


def _build_timeline(musicxml_path: Path) -> dict | None:
    """Build playback events and report anomalies at their written positions."""
    try:
        from music21 import converter
        from playback import build_score_events

        score = converter.parse(str(musicxml_path))
        written, events = build_score_events(score)
        representative_pitches = [
            [sum(event["midis"]) / len(event["midis"]) for event in part]
            for part in written
        ]
        return {
            "events": events,
            "octave_anomalies": _detect_octave_anomalies(written, representative_pitches),
        }
    except Exception:
        log.exception("build_timeline failed: %s", musicxml_path)
        return None


def _detect_octave_anomalies(parts_events, parts_repr_pitch, window=3, threshold=7.0):
    """Detect isolated octave jumps per part (Audiveris high/low octave error).
    For each onset with pitches, compare to local mean of +/-window neighbors.
    If all midis deviate >threshold semitones AND +-12 makes it closer, flag.
    Returns per-part list of anomaly dicts.
    """
    out = []
    for events, repr_pitch in zip(parts_events, parts_repr_pitch):
        idx_with_pitch = [i for i, e in enumerate(events) if e.get("midis")]
        anomalies = []
        if len(idx_with_pitch) < 3:
            out.append(anomalies)
            continue
        for n, i in enumerate(idx_with_pitch):
            cur = repr_pitch[n]
            neigh = []
            for j_idx in range(max(0, n - window), n):
                neigh.append(repr_pitch[j_idx])
            for j_idx in range(n + 1, min(len(idx_with_pitch), n + 1 + window)):
                neigh.append(repr_pitch[j_idx])
            if not neigh:
                continue
            local_mean = sum(neigh) / len(neigh)
            diff = cur - local_mean
            if abs(diff) <= threshold:
                continue
            cand_up = [m + 12 for m in events[i]["midis"] if 0 <= m + 12 <= 127]
            cand_dn = [m - 12 for m in events[i]["midis"] if 0 <= m - 12 <= 127]
            cand_up_dist = abs(sum(cand_up) / max(1, len(cand_up)) - local_mean) if cand_up else 1e9
            cand_dn_dist = abs(sum(cand_dn) / max(1, len(cand_dn)) - local_mean) if cand_dn else 1e9
            cur_dist = abs(diff)
            best = None
            direction = ""
            if cand_up_dist < cur_dist and cand_up_dist <= cand_dn_dist:
                best = cand_up
                direction = "+12"
            elif cand_dn_dist < cur_dist:
                best = cand_dn
                direction = "-12"
            if best is None:
                continue
            anomalies.append({
                "onset_idx": i,
                "onset_t": events[i]["t"],
                "current_midis": list(events[i]["midis"]),
                "suggested_midis": best,
                "local_mean_midi": round(local_mean, 2),
                "delta_semitones": round(diff, 2),
                "reason": "local-mean diff {:+.1f} st, suggest {}".format(diff, direction),
            })
        out.append(anomalies)
    return out

def _detect_rhythm_anomalies(musicxml_path):
    """Detect time signature jumps and onset-density anomalies per part.
    Returns per-part list of dicts with keys:
        measure_idx, kind, severity, message, [bar_dur, ref_bar_dur, density, median_density]
    """
    try:
        from music21 import converter, meter, stream
    except Exception as e:
        log.error("detect_rhythm_anomalies import failed: %s", e)
        return []
    try:
        sc = converter.parse(str(musicxml_path))
    except Exception as e:
        log.error("detect_rhythm_anomalies parse failed: %s", e)
        return []
    out = []
    for part in sc.parts:
        anomalies = []
        measures = list(part.getElementsByClass(stream.Measure))
        if not measures:
            out.append(anomalies)
            continue
        bar_durs = []
        for m in measures:
            ts = m.timeSignature or m.getContextByClass(meter.TimeSignature)
            bd = float(ts.barDuration.quarterLength) if ts else None
            bar_durs.append(bd)
        valid_bds = sorted([bd for bd in bar_durs if bd is not None])
        # ?????????????????????
        ref = valid_bds[len(valid_bds) // 2] if valid_bds else 4.0
        for idx, bd in enumerate(bar_durs):
            if bd is None:
                anomalies.append({
                    "measure_idx": idx,
                    "kind": "missing_timesig",
                    "severity": "warn",
                    "message": "measure {} has no time signature (ref {})".format(idx+1, round(ref,3)),
                    "ref_bar_dur": round(ref, 3),
                })
                continue
            if bd > ref * 1.6 or bd < ref * 0.6:
                anomalies.append({
                    "measure_idx": idx,
                    "kind": "timesig_jump",
                    "severity": "error",
                    "message": "measure {} bar_dur {} vs ref {:.2f}".format(idx+1, bd, ref),
                    "bar_dur": bd,
                    "ref_bar_dur": round(ref, 3),
                })
        densities = []
        for idx, m in enumerate(measures):
            count = sum(1 for _ in m.flatten().notes)
            dur = bar_durs[idx] if idx < len(bar_durs) and bar_durs[idx] else 4.0
            densities.append(count / dur if dur > 0 else 0.0)
        if densities:
            sorted_d = sorted(densities)
            med = sorted_d[len(sorted_d) // 2]
            for idx, d in enumerate(densities):
                if med <= 0:
                    continue
                if d > med * 3.0 or (d > 3.0 and med < 1.0):
                    anomalies.append({
                        "measure_idx": idx,
                        "kind": "high_density",
                        "severity": "warn",
                        "message": "measure {} density {:.2f}/beat vs med {:.2f}".format(idx+1, d, med),
                        "density": round(d, 2),
                        "median_density": round(med, 2),
                    })
        out.append(anomalies)
    return out


# 静态资源
app.mount("/static", StaticFiles(directory=str(FRONTEND)), name="static")
app.mount("/outputs", StaticFiles(directory=str(OUTPUTS)), name="outputs")


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    """对 /static/* 路径不发缓存头，避免浏览器在修后台后仍拿老 JS/CSS。"""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


@app.get("/")
def index() -> FileResponse:
    resp = FileResponse(FRONTEND / "index.html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.post("/api/transcribe")
async def transcribe(
    files: list[UploadFile] = File(...),
    job_id: str | None = Form(default=None),
) -> JSONResponse:
    if not files:
        raise HTTPException(400, "no files")

    if job_id:
        job_id = _safe_job_id(job_id)
    else:
        job_id = f"{int(time.time())}_{uuid.uuid4().hex[:8]}"
    job_upload = UPLOADS / job_id
    job_output = OUTPUTS / job_id
    job_upload.mkdir(parents=True, exist_ok=True)
    job_output.mkdir(parents=True, exist_ok=True)

    image_paths: list[Path] = []
    # 按原始文件名自然排序，保证页顺序稳定（浏览器多选顺序不可靠）。
    ordered = sorted(files, key=lambda f: _natural_key(f.filename or ""))
    for idx, up in enumerate(ordered, 1):
        suffix = Path(up.filename or f"page_{idx}").suffix or ".png"
        dst = job_upload / f"page_{idx:03d}{suffix}"
        with open(dst, "wb") as f:
            shutil.copyfileobj(up.file, f)
        image_paths.append(dst)

    filenames = [up.filename or f"page_{idx + 1}" for idx, up in enumerate(ordered)]
    log.info(
        "job=%s engine=audiveris pages=%d order=%s",
        job_id,
        len(image_paths),
        filenames,
    )

    try:
        eng = AudiverisEngine()
        musicxml = await run_in_threadpool(eng.transcribe, image_paths, job_output)
    except OmrError as e:
        log.exception("OMR failed")
        raise HTTPException(500, f"OMR engine error: {e}") from e
    except Exception as e:  # noqa: BLE001
        log.exception("Unexpected failure")
        raise HTTPException(500, f"Unexpected: {e}") from e

    # 确保输出文件叫 score.musicxml
    if musicxml.name != "score.musicxml":
        target = job_output / "score.musicxml"
        shutil.copy(musicxml, target)
        musicxml = target

    rel_url = f"/outputs/{job_id}/score.musicxml"
    fingerprint = _image_fingerprint(image_paths)
    playback_bpm = _matching_playback_bpm(job_id, len(image_paths), fingerprint)
    _write_metadata(job_id, filenames, fingerprint=fingerprint, playback_bpm=playback_bpm)
    timeline = _build_timeline(musicxml) or {"events": None, "octave_anomalies": []}
    rhythm = _detect_rhythm_anomalies(musicxml)
    return JSONResponse(
        {
            "job_id": job_id,
            "engine": "audiveris",
            "pages": len(image_paths),
            "playback_bpm": playback_bpm,
            "musicxml_url": rel_url,
            "events": timeline["events"],
            "octave_anomalies": timeline["octave_anomalies"],
            "rhythm_anomalies": rhythm,
        }
    )


@app.get("/api/transcribe/progress/{job_id}")
def transcribe_progress(job_id: str) -> dict:
    """返回指定 job 的实时进度：已完成页数 + 当前阶段。"""
    job_id = _safe_job_id(job_id)
    upload_dir = UPLOADS / job_id
    output_dir = OUTPUTS / job_id

    total = 0
    if upload_dir.is_dir():
        total = sum(1 for p in upload_dir.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"})

    completed = 0
    current_page = 0
    stage = ""
    last_log: Path | None = None
    native_book = False
    if output_dir.is_dir():
        logs = list(output_dir.glob("recognition-*/*/recognition-*.log"))
        native_book = bool(logs)
        if not native_book:
            logs = list(output_dir.glob("*.log"))
            completed = sum(1 for p in output_dir.glob("*.mxl") if p.is_file())
        last_log = max(logs, key=lambda p: p.stat().st_mtime, default=None)
        if last_log and not native_book:
            m = re.search(r"page_(\d+)", last_log.name)
            if m:
                current_page = int(m.group(1))

    if last_log and last_log.exists():
        try:
            with open(last_log, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 4096))
                tail = f.read().decode("utf-8", errors="replace")
            for line in reversed(tail.splitlines()):
                m = re.search(
                    r"(?:\[recognition(?:#(\d+))?\]\s+)?StepMonitoring\.java:\d+\s*\|\s*(\w+)",
                    line,
                )
                if m:
                    stage = m.group(2)
                    if native_book:
                        current_page = int(m.group(1) or 1)
                        completed = current_page - 1
                    break
        except OSError:
            pass

    done = (output_dir / "score.musicxml").exists()
    if done and total:
        completed = total
    return {
        "job_id": job_id,
        "total_pages": total,
        "completed_pages": completed,
        "current_page": current_page,
        "stage": stage,
        "done": done,
    }


@app.get("/api/history")
def history() -> dict:
    """列出历史识别结果，供前端直接重新打开。"""
    items = []
    for job_dir in OUTPUTS.iterdir():
        if not job_dir.is_dir():
            continue
        if not (job_dir / "score.musicxml").exists():
            continue
        items.append(_read_metadata(job_dir.name))
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return {"items": items}


@app.get("/api/history/{job_id}")
def load_history(job_id: str) -> dict:
    """打开某次历史识别，返回 MusicXML 路径和播放时间轴。"""
    job_id = _safe_job_id(job_id)
    meta = _read_metadata(job_id)
    if not meta["has_musicxml"]:
        raise HTTPException(404, "MusicXML file not found")
    musicxml = OUTPUTS / job_id / "score.musicxml"
    timeline = _build_timeline(musicxml)
    return {
        **meta,
        "engine": "audiveris",
        "events": timeline["events"] if timeline else None,
        "octave_anomalies": timeline["octave_anomalies"] if timeline else [],
        "rhythm_anomalies": _detect_rhythm_anomalies(musicxml),
    }


@app.patch("/api/history/{job_id}")
async def rename_history(job_id: str, request: Request) -> dict:
    """修改历史曲谱的标题。"""
    job_id = _safe_job_id(job_id)
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"invalid json: {exc}") from exc
    new_title = (payload or {}).get("title", "")
    if not isinstance(new_title, str) or not new_title.strip():
        raise HTTPException(400, "title is required")
    new_title = new_title.strip()[:200]
    job_output = OUTPUTS / job_id
    if not job_output.is_dir():
        raise HTTPException(404, "job not found")
    meta_path = job_output / "metadata.json"
    meta: dict = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            meta = {}
    meta["job_id"] = job_id
    meta["title"] = new_title
    meta.setdefault("created_at", _iso_from_job_id(job_id))
    meta.setdefault("pages", _count_upload_pages(job_id) or 0)
    meta.setdefault("engine", "audiveris")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return _read_metadata(job_id)


@app.delete("/api/history/{job_id}")
def delete_history(job_id: str) -> dict:
    """删除单个历史曲谱（outputs + uploads）。"""
    job_id = _safe_job_id(job_id)
    removed = []
    for base in (OUTPUTS, UPLOADS):
        target = base / job_id
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed.append(str(target))
    return {"ok": True, "removed": removed}


@app.delete("/api/history")
def clear_history() -> dict:
    """清除全部历史曲谱。"""
    removed = 0
    for base in (OUTPUTS, UPLOADS):
        if not base.is_dir():
            continue
        for child in base.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
    return {"ok": True, "removed": removed}



def _apply_score_edits(job_id):
    """Reload MusicXML + return full inspection (events + anomalies)."""
    job_output = OUTPUTS / job_id
    musicxml_path = job_output / "score.musicxml"
    if not musicxml_path.exists():
        raise HTTPException(404, "MusicXML file not found")
    timeline = _build_timeline(musicxml_path)
    rhythm = _detect_rhythm_anomalies(musicxml_path)
    return {
        "events": timeline["events"] if timeline else None,
        "octave_anomalies": timeline["octave_anomalies"] if timeline else [],
        "rhythm_anomalies": rhythm,
    }

@app.post("/api/score/{job_id}/fix-octave")
async def fix_octave(job_id: str, request: Request):
    """Replace pitches of the note(s) at onset_t in the given part."""
    job_id = _safe_job_id(job_id)
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "invalid json: {}".format(exc)) from exc
    part_idx = int(payload.get("part_idx", -1))
    onset_t = payload.get("onset_t")
    new_midis = payload.get("new_midis")
    if part_idx < 0 or onset_t is None or not isinstance(new_midis, list):
        raise HTTPException(400, "part_idx/onset_t/new_midis required")
    try:
        onset_t = float(onset_t)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "onset_t invalid: {}".format(exc)) from exc
    new_midis = [int(m) for m in new_midis]
    if any(not 0 <= m <= 127 for m in new_midis):
        raise HTTPException(400, "new_midis out of MIDI range")

    musicxml_path = OUTPUTS / job_id / "score.musicxml"
    if not musicxml_path.exists():
        raise HTTPException(404, "MusicXML file not found")

    try:
        from music21 import chord as m21chord, converter, note as m21note
        sc = converter.parse(str(musicxml_path))
        parts = list(sc.parts)
        if part_idx >= len(parts):
            raise HTTPException(400, "part_idx out of range (have {} parts)".format(len(parts)))
        part = parts[part_idx]
        target_notes = [n for n in part.flatten().notes if abs(float(n.offset) - onset_t) < 1e-4]
        if not target_notes:
            raise HTTPException(404, "no notes at that onset")
        max_dur = max(float(n.duration.quarterLength) for n in target_notes) if target_notes else 1.0
        if len(new_midis) >= 2:
            new_el = m21chord.Chord(new_midis)
        else:
            new_el = m21note.Note(new_midis[0])
        new_el.duration.quarterLength = max_dur
        try:
            meas = target_notes[0].getContextByClass("Measure")
            for n in target_notes:
                meas.remove(n)
            meas.insert(onset_t, new_el)
        except Exception:
            part.insert(onset_t, new_el)
            for n in target_notes:
                try:
                    part.remove(n)
                except Exception:
                    pass
        sc.write("musicxml", fp=str(musicxml_path))
        log.info("fix_octave job=%s part=%d onset=%.4f -> %s", job_id, part_idx, onset_t, new_midis)
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("fix_octave failed")
        raise HTTPException(500, "fix_octave failed: {}".format(exc)) from exc
    return _apply_score_edits(job_id)

@app.post("/api/score/{job_id}/transpose-part")
async def transpose_part(job_id: str, request: Request):
    """Transpose one part by N semitones."""
    job_id = _safe_job_id(job_id)
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "invalid json: {}".format(exc)) from exc
    part_idx = int(payload.get("part_idx", -1))
    semitones = int(payload.get("semitones", 0))
    if part_idx < 0:
        raise HTTPException(400, "part_idx required")
    if not -24 <= semitones <= 24:
        raise HTTPException(400, "semitones out of range")
    musicxml_path = OUTPUTS / job_id / "score.musicxml"
    if not musicxml_path.exists():
        raise HTTPException(404, "MusicXML file not found")
    try:
        from music21 import converter
        sc = converter.parse(str(musicxml_path))
        parts = list(sc.parts)
        if part_idx >= len(parts):
            raise HTTPException(400, "part_idx out of range (have {} parts)".format(len(parts)))
        parts[part_idx] = parts[part_idx].transpose(semitones)
        sc2 = type(sc)()
        for p in parts:
            sc2.append(p)
        sc2.write("musicxml", fp=str(musicxml_path))
        log.info("transpose_part job=%s part=%d semi=%+d", job_id, part_idx, semitones)
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("transpose_part failed")
        raise HTTPException(500, "transpose_part failed: {}".format(exc)) from exc
    return _apply_score_edits(job_id)

@app.post("/api/score/{job_id}/fix-timesig")
async def fix_timesig(job_id: str, request: Request):
    """Set time signature for one measure and renormalize its contents."""
    job_id = _safe_job_id(job_id)
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "invalid json: {}".format(exc)) from exc
    part_idx = int(payload.get("part_idx", -1))
    measure_idx = int(payload.get("measure_idx", -1))
    num = int(payload.get("numerator", 0))
    den = int(payload.get("denominator", 0))
    if part_idx < 0 or measure_idx < 0 or num <= 0 or den <= 0:
        raise HTTPException(400, "part_idx/measure_idx/numerator/denominator required")
    musicxml_path = OUTPUTS / job_id / "score.musicxml"
    if not musicxml_path.exists():
        raise HTTPException(404, "MusicXML file not found")
    try:
        from music21 import converter, meter, note as m21note, stream
        sc = converter.parse(str(musicxml_path))
        parts = list(sc.parts)
        if part_idx >= len(parts):
            raise HTTPException(400, "part_idx out of range")
        part = parts[part_idx]
        measures = list(part.getElementsByClass(stream.Measure))
        if measure_idx >= len(measures):
            raise HTTPException(400, "measure_idx out of range (have {} measures)".format(len(measures)))
        m = measures[measure_idx]
        m.timeSignature = meter.TimeSignature("{}/{}".format(num, den))
        bd = float(m.timeSignature.barDuration.quarterLength)
        eps = 1e-6
        for el in list(m.recurse().notesAndRests):
            off = float(el.offset)
            dur = float(el.duration.quarterLength)
            if off >= bd - eps:
                m.remove(el, recurse=True)
            elif off + dur > bd + eps:
                el.duration.quarterLength = bd - off
        ht = float(m.highestTime)
        if ht < bd - eps:
            r = m21note.Rest()
            r.duration.quarterLength = bd - ht
            m.insert(ht, r)
        sc.write("musicxml", fp=str(musicxml_path))
        log.info("fix_timesig job=%s part=%d measure=%d -> %d/%d", job_id, part_idx, measure_idx, num, den)
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("fix_timesig failed")
        raise HTTPException(500, "fix_timesig failed: {}".format(exc)) from exc
    return _apply_score_edits(job_id)



@app.get("/api/runtime")
def runtime_info() -> dict:
    """展示给用户和交付对象看的运行环境检查。"""
    exe = AudiverisEngine.default_exe_path()
    java = _java_version()
    return {
        "audiveris": {
            "ok": exe.exists(),
            "path": str(exe),
            "source": AudiverisEngine.config_source_label(),
            "required": "Audiveris 5.x（当前项目按本机 Audiveris.exe 调用方式适配）",
        },
        "java": {
            **java,
            "required": "Java 8 64-bit（本机验证为 1.8.0_391；Audiveris 5.x 通常使用 Java 8）",
        },
        "python": {
            "required_packages": ["fastapi", "uvicorn", "python-multipart", "music21", "Pillow"],
            "packages": {
                "fastapi": importlib.util.find_spec("fastapi") is not None,
                "uvicorn": importlib.util.find_spec("uvicorn") is not None,
                "python-multipart": importlib.util.find_spec("multipart") is not None,
                "music21": importlib.util.find_spec("music21") is not None,
                "Pillow": importlib.util.find_spec("PIL") is not None,
            },
        },
        "install_note": "给别人使用时：先安装 Java 8 64-bit，再安装 Audiveris，并把 Audiveris.exe 路径写入 AUDIVERIS_EXE；或把 audiveris.py 默认路径改成对方机器路径。",
    }


@app.post("/api/audiveris/browse")
def audiveris_browse() -> dict:
    """在服务端弹出 Windows 文件选择对话框，返回选中的 Audiveris.exe 路径。"""
    if os.name != "nt":
        raise HTTPException(400, "browse only supported on Windows")
    script = (
        "Add-Type -AssemblyName System.Windows.Forms | Out-Null;"
        "$dlg = New-Object System.Windows.Forms.OpenFileDialog;"
        "$dlg.Filter = 'Audiveris.exe|Audiveris.exe|\u53ef\u6267\u884c\u6587\u4ef6 (*.exe)|*.exe|\u6240\u6709\u6587\u4ef6 (*.*)|*.*';"
        "$dlg.Title = '\u9009\u62e9 Audiveris.exe';"
        "$dlg.Multiselect = $false;"
        "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.FileName }"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", script],
            capture_output=True,
            text=True,
            timeout=300,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "cancelled": True, "path": ""}
    selected = (result.stdout or "").strip()
    if not selected:
        return {"ok": False, "cancelled": True, "path": ""}
    p = Path(selected)
    return {"ok": p.exists(), "cancelled": False, "path": str(p)}


@app.post("/api/audiveris/probe")
def audiveris_probe() -> dict:
    """调用当前配置的 Audiveris.exe -help，验证实际可运行。"""
    exe = AudiverisEngine.default_exe_path()
    if not exe.exists():
        raise HTTPException(400, f"audiveris not found: {exe}")
    try:
        result = subprocess.run(
            [str(exe), "-help"],
            capture_output=True,
            text=True,
            timeout=90,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        raise HTTPException(400, f"cannot launch audiveris: {exc}") from exc
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "runnable": False,
            "path": str(exe),
            "message": "Audiveris -help 超时（90s），可能 JRE 启动异常或 Audiveris 深度腰斩",
        }
    output = (result.stdout or "") + (result.stderr or "")
    excerpt = output.strip().splitlines()[:6]
    runnable = "audiveris" in output.lower() or "syntax" in output.lower()
    return {
        "ok": runnable,
        "runnable": runnable,
        "return_code": result.returncode,
        "path": str(exe),
        "output_excerpt": "\n".join(excerpt),
    }


@app.get("/api/audiveris/config")
def audiveris_config_get() -> dict:
    exe = AudiverisEngine.default_exe_path()
    return {
        "path": str(exe),
        "exists": exe.exists(),
        "source": AudiverisEngine.config_source_label(),
    }


@app.post("/api/audiveris/config")
async def audiveris_config_set(request: Request) -> dict:
    """保存用户选中的 Audiveris.exe 路径。保存前跑一次 -help 验明是 Audiveris。"""
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"invalid json: {exc}") from exc
    raw_path = (payload or {}).get("path", "")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise HTTPException(400, "path is required")
    candidate = Path(raw_path.strip())
    if not candidate.exists():
        raise HTTPException(400, f"path not found: {candidate}")
    if not candidate.is_file():
        raise HTTPException(400, f"path must be a file (Audiveris.exe): {candidate}")

    # 验证选中的 exe 确实是 Audiveris，避免用户选错为别的软件。
    try:
        result = subprocess.run(
            [str(candidate), "-help"],
            capture_output=True,
            text=True,
            timeout=90,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        raise HTTPException(400, f"cannot launch: {exc}") from exc
    except subprocess.TimeoutExpired:
        raise HTTPException(
            400,
            "启动该程序 -help 超时；请确认选中的是 Audiveris.exe 且 Java 环境正常",
        )
    output = ((result.stdout or "") + (result.stderr or "")).lower()
    if "audiveris" not in output and "syntax" not in output:
        first_line = ((result.stdout or result.stderr or "").strip().splitlines() or [""])[0]
        snippet = f"；输出首行：{first_line}" if first_line else ""
        raise HTTPException(
            400,
            f"该文件不是 Audiveris（运行 -help 返回码 {result.returncode}）{snippet}",
        )

    save_audiveris_config(str(candidate))
    return {
        "ok": True,
        "path": str(candidate),
        "source": AudiverisEngine.config_source_label(),
        "return_code": result.returncode,
    }


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


@app.get("/api/download/midi/{job_id}")
def download_midi(job_id: str) -> FileResponse:
    """下载 MIDI 文件。

    从 MusicXML 转换为 MIDI，使用 music21。
    """
    job_output = OUTPUTS / job_id
    musicxml_path = job_output / "score.musicxml"
    midi_path = job_output / "score.mid"

    if not musicxml_path.exists():
        raise HTTPException(404, "MusicXML file not found")

    # 如果 MIDI 已存在，直接返回
    if midi_path.exists():
        return FileResponse(midi_path, media_type="audio/midi", filename=f"score_{job_id}.mid")

    # 转换 MusicXML → MIDI
    try:
        from music21 import converter

        sc = converter.parse(str(musicxml_path))
        sc.write("midi", fp=str(midi_path))
        log.info("MIDI exported: %s", midi_path)
        return FileResponse(midi_path, media_type="audio/midi", filename=f"score_{job_id}.mid")
    except Exception as e:
        log.exception("MIDI export failed")
        raise HTTPException(500, f"MIDI export failed: {e}") from e
