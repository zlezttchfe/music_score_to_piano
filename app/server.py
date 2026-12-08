"""FastAPI web server for the Sheet Music Recognition & Piano Player app."""
from __future__ import annotations

import json
import shutil
import threading
import traceback
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, settings
from .omr.ai_review import test_connection
from .omr.import_score import import_digital_score
from .omr.pipeline import recognize, run_ai_review_on_existing, run_ai_review_single_measure

ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = ROOT / "app" / "static"

app = FastAPI(title="琴谱识别与钢琴播放")

# Serialize recognition jobs so CPU/RAM stay responsive
_job_lock = threading.Lock()


@app.on_event("startup")
def _startup():
    db.init_db()


def _save_job_result(sid: str, res: dict, done_msg: str = "识别完成") -> None:
    result_file = db.song_dir(sid) / "result.json"
    result_file.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    pb = res["playback"]
    summary = res["summary"]
    db.update_song(
        sid,
        status="done",
        progress=1.0,
        message=done_msg,
        error="",
        measures=summary["measures"],
        flagged_count=len(summary["flagged"]),
        duration=pb["duration"],
        tempo=pb["tempo"],
    )


def _run_job(sid: str, image_paths: list[Path], reuse: bool = False):
    with _job_lock:
        db.update_song(sid, status="running", progress=0.01, message="准备开始识别...", error="")
        work = db.song_dir(sid) / "work"
        try:
            cfg = settings.load_settings()

            def on_progress(p: float, msg: str):
                db.update_song(sid, progress=round(float(p), 3), message=msg)

            res = recognize(image_paths, work, progress=on_progress, reuse=reuse, settings=cfg)
            _save_job_result(sid, res, "识别完成")
        except Exception as exc:
            traceback.print_exc()
            db.update_song(
                sid,
                status="error",
                message="识别失败",
                error=str(exc) or "未知错误",
            )


def _run_ai_review_job(sid: str, image_paths: list[Path]):
    with _job_lock:
        db.update_song(sid, status="running", progress=0.02, message="准备启动 AI 视觉复查...", error="")
        work = db.song_dir(sid) / "work"
        try:
            cfg = settings.load_settings()

            def on_progress(p: float, msg: str):
                db.update_song(sid, progress=round(float(p), 3), message=msg)

            res = run_ai_review_on_existing(image_paths, work, cfg, progress=on_progress)
            ai_info = res["summary"].get("ai_info") or {}
            msg = f"AI 复查完成（核查 {ai_info.get('checked', 0)} 小节，修正 {ai_info.get('fixed', 0)} 处）"
            _save_job_result(sid, res, msg)
        except Exception as exc:
            traceback.print_exc()
            # Keep previous result playable — revert status back to done if result.json exists, but report error
            res_file = db.song_dir(sid) / "result.json"
            db.update_song(
                sid,
                status="done" if res_file.exists() else "error",
                progress=1.0 if res_file.exists() else 0.0,
                message="AI 复查失败",
                error=str(exc) or "AI 复查出错",
            )


class RenameBody(BaseModel):
    title: str


class SingleMeasureReviewBody(BaseModel):
    hint: str = ""


class SettingsBody(BaseModel):
    ai_enabled: Optional[bool] = None
    provider: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None
    review_mode: Optional[str] = None
    use_homr: Optional[bool] = None


# ---------------- Settings & AI API ----------------

@app.get("/api/settings")
def api_get_settings():
    return settings.get_public_settings()


@app.post("/api/settings")
def api_save_settings(body: SettingsBody):
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    settings.save_settings(patch)
    return settings.get_public_settings()


@app.post("/api/settings/test")
def api_test_settings(body: SettingsBody):
    cfg = settings.load_settings()
    for k, v in body.model_dump().items():
        if v is None:
            continue
        if k == "api_key" and v == settings.KEEP_KEY_SENTINEL:
            continue
        cfg[k] = v
    try:
        return test_connection(cfg)
    except Exception as exc:
        raise HTTPException(400, str(exc))


# ---------------- Songs CRUD & Jobs ----------------

@app.get("/api/songs")
def api_list_songs(q: str = ""):
    return {"songs": db.list_songs(q)}


@app.post("/api/songs")
async def api_create_song(
    title: str = Form(""),
    files: List[UploadFile] = File(...),
):
    if not files:
        raise HTTPException(400, "请至少上传一张琴谱图片")
    clean_title = title.strip()
    if not clean_title:
        clean_title = Path(files[0].filename or "未命名曲目").stem

    temp_names = []
    raw_items = []
    for idx, uf in enumerate(files):
        ext = Path(uf.filename or ".jpg").suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
            ext = ".jpg"
        fname = f"page_{idx:03d}{ext}"
        data = await uf.read()
        if not data:
            continue
        temp_names.append(fname)
        raw_items.append((fname, data))

    if not raw_items:
        raise HTTPException(400, "上传的文件为空")

    song = db.create_song(clean_title, temp_names)
    sid = song["id"]
    pdir = db.song_dir(sid) / "pages"
    pdir.mkdir(parents=True, exist_ok=True)
    img_paths = []
    for fname, data in raw_items:
        p = pdir / fname
        p.write_bytes(data)
        img_paths.append(p)

    t = threading.Thread(target=_run_job, args=(sid, img_paths, False), daemon=True)
    t.start()
    return song


@app.post("/api/songs/import")
async def api_import_score(
    title: str = Form(""),
    file: UploadFile = File(...),
):
    """Lossless import of .mxl / .musicxml / .xml / .mid / .midi files."""
    fname = file.filename or "score.mxl"
    ext = Path(fname).suffix.lower()
    if ext not in (".mxl", ".musicxml", ".xml", ".mid", ".midi"):
        raise HTTPException(400, "仅支持导入 .mxl、.musicxml、.xml、.mid、.midi 文件")
    data = await file.read()
    if not data:
        raise HTTPException(400, "上传的文件为空")
    clean_title = title.strip() or Path(fname).stem

    song = db.create_song(clean_title, [])
    sid = song["id"]
    sdir = db.song_dir(sid)
    sdir.mkdir(parents=True, exist_ok=True)
    src_path = sdir / f"source{ext}"
    src_path.write_bytes(data)
    try:
        page_fnames, res = import_digital_score(src_path, sdir / "pages")
        db.update_song(sid, page_count=len(page_fnames), pages_json=json.dumps(page_fnames, ensure_ascii=False))
        _save_job_result(sid, res, "无损导入完成")
        return db.get_song(sid)
    except Exception as exc:
        db.delete_song(sid)
        shutil.rmtree(sdir, ignore_errors=True)
        raise HTTPException(400, f"解析文件失败：{exc}")


@app.get("/api/songs/{sid}")
def api_get_song(sid: str):
    song = db.get_song(sid)
    if not song:
        raise HTTPException(404, "未找到该曲目")
    res_file = db.song_dir(sid) / "result.json"
    result = None
    if res_file.exists():
        result = json.loads(res_file.read_text(encoding="utf-8"))
    song["result"] = result
    song["page_urls"] = [f"/api/songs/{sid}/pages/{i}" for i in range(song["page_count"])]
    song["can_ai_review"] = (db.song_dir(sid) / "work" / "state.json").exists()
    return song


@app.get("/api/songs/{sid}/status")
def api_song_status(sid: str):
    song = db.get_song(sid)
    if not song:
        raise HTTPException(404, "未找到该曲目")
    return {
        "id": song["id"],
        "status": song["status"],
        "progress": song["progress"],
        "message": song["message"],
        "error": song["error"],
    }


@app.patch("/api/songs/{sid}")
def api_rename_song(sid: str, body: RenameBody):
    song = db.get_song(sid)
    if not song:
        raise HTTPException(404, "未找到该曲目")
    new_title = body.title.strip()
    if not new_title:
        raise HTTPException(400, "曲名不能为空")
    db.update_song(sid, title=new_title)
    return db.get_song(sid)


@app.delete("/api/songs/{sid}")
def api_delete_song(sid: str):
    ok = db.delete_song(sid)
    if not ok:
        raise HTTPException(404, "未找到该曲目")
    sdir = db.song_dir(sid)
    if sdir.exists():
        shutil.rmtree(sdir, ignore_errors=True)
    return {"deleted": True}


@app.post("/api/songs/{sid}/reprocess")
def api_reprocess_song(sid: str):
    song = db.get_song(sid)
    if not song:
        raise HTTPException(404, "未找到该曲目")
    if song["status"] in ("pending", "running"):
        raise HTTPException(409, "该曲目正在识别中")
    pdir = db.song_dir(sid) / "pages"
    img_paths = [pdir / fname for fname in song["pages"]]
    if not img_paths or not all(p.exists() for p in img_paths):
        raise HTTPException(400, "原图缺失，无法重新识别")
    db.update_song(sid, status="pending", progress=0.0, message="排队等待重新识别...", error="")
    t = threading.Thread(target=_run_job, args=(sid, img_paths, False), daemon=True)
    t.start()
    return db.get_song(sid)


@app.post("/api/songs/{sid}/ai-review")
def api_ai_review_song(sid: str):
    song = db.get_song(sid)
    if not song:
        raise HTTPException(404, "未找到该曲目")
    if song["status"] in ("pending", "running"):
        raise HTTPException(409, "该曲目正在处理中")
    cfg = settings.load_settings()
    if not cfg.get("api_key"):
        raise HTTPException(400, "请先在右上角「AI 设置」里填写 API Key")
    if not (db.song_dir(sid) / "work" / "state.json").exists():
        raise HTTPException(400, "该曲目没有可复查的本地识别缓存，请先点「重新识别」")
    pdir = db.song_dir(sid) / "pages"
    img_paths = [pdir / fname for fname in song["pages"]]
    db.update_song(sid, status="pending", progress=0.0, message="排队等待 AI 视觉复查...", error="")
    t = threading.Thread(target=_run_ai_review_job, args=(sid, img_paths), daemon=True)
    t.start()
    return db.get_song(sid)


@app.post("/api/songs/{sid}/measures/{mi}/ai-review")
def api_ai_review_single_measure(sid: str, mi: int, body: SingleMeasureReviewBody):
    song = db.get_song(sid)
    if not song:
        raise HTTPException(404, "未找到该曲目")
    if song["status"] in ("pending", "running"):
        raise HTTPException(409, "该曲目正在处理中，请稍候")
    cfg = settings.load_settings()
    if not cfg.get("api_key"):
        raise HTTPException(400, "请先在右上角「AI 设置」里填写 API Key")
    work = db.song_dir(sid) / "work"
    if not (work / "state.json").exists():
        raise HTTPException(400, "该曲目没有可复查的本地缓存，请先点「重新识别」")
    pdir = db.song_dir(sid) / "pages"
    img_paths = [pdir / fname for fname in song["pages"]]
    with _job_lock:
        try:
            res, rep = run_ai_review_single_measure(img_paths, work, mi, cfg, user_hint=body.hint)
            msg = f"第 {mi + 1} 小节 AI 复查完成" + ("（已修正）" if rep["changed"] else "（核对无误）")
            _save_job_result(sid, res, msg)
        except Exception as exc:
            traceback.print_exc()
            raise HTTPException(400, str(exc) or "单小节 AI 复查失败")
    updated = api_get_song(sid)
    return {"song": updated, "review": rep}


@app.get("/api/songs/{sid}/pages/{page_idx}")
def api_get_page(sid: str, page_idx: int):
    song = db.get_song(sid)
    if not song or page_idx < 0 or page_idx >= len(song["pages"]):
        raise HTTPException(404, "页面不存在")
    p = db.song_dir(sid) / "pages" / song["pages"][page_idx]
    if not p.exists():
        raise HTTPException(404, "图片文件不存在")
    return FileResponse(p)


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
