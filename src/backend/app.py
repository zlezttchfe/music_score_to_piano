"""乐谱识别 Web 服务。

- POST /api/transcribe: 上传图片 + 选择引擎，返回 MusicXML 路径
- GET  /outputs/<job>/score.musicxml: 静态返回
- GET  /: 前端 SPA
- GET  /static/*: 前端资源
"""
from __future__ import annotations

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
        "musicxml_url": f"/outputs/{job_id}/score.musicxml",
        "has_musicxml": musicxml_path.exists(),
        "has_midi": (job_output / "score.mid").exists(),
        "size": musicxml_path.stat().st_size if musicxml_path.exists() else 0,
    }


def _write_metadata(job_id: str, pages: int, filenames: list[str]) -> None:
    """保存识别历史元数据。"""
    job_output = OUTPUTS / job_id
    title = filenames[0] if filenames else f"历史曲谱 {job_id}"
    payload = {
        "job_id": job_id,
        "title": title,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "pages": pages,
        "filenames": filenames,
        "engine": "audiveris",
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


def _build_timeline(musicxml_path: Path) -> list[list[dict]] | None:
    """用 music21 从 MusicXML 抽出权威音符时间轴（按声部分轨）。

    返回每个声部独立的事件列表：[[events_part0], [events_part1], ...]
    每个事件: {t, d, midis}，单位四分音符（quarterLength）。
    - t: 起始偏移（从曲子开头）
    - d: 该 onset 上新触发音的最大时值（已响的延续音不重复触发）
    - midis: 该 onset 同时新触发的所有 MIDI 音高（C4=60）

    **关键修复**：在声部内用「是否还在响」判断，避免延续音被同一声部
    后续事件重复触发（如左手长音 2 拍，右手每拍触发一次，左手的音
    在每拍都重新触发 →「突然加速」听感）。

    失败返回 None，前端回退到 OSMD 提取。
    """
    try:
        from collections import defaultdict

        from music21 import converter

        sc = converter.parse(str(musicxml_path))
        parts_events: list[list[dict]] = []
        for part in sc.parts:
            notes_by_onset: dict[float, list] = defaultdict(list)
            for n in part.flatten().notes:
                off = float(n.offset)
                dur = float(n.duration.quarterLength)
                pitches = getattr(n, "pitches", None) or [n.pitch]
                for p in pitches:
                    m = p.midi
                    if 0 <= m <= 127:
                        notes_by_onset[off].append((m, off + dur))

            onsets = sorted(notes_by_onset)
            events: list[dict] = []
            for i, onset in enumerate(onsets):
                # 找此 onset 时还在响的音（前一个 onset 起、未结束的同 midi）
                active: set = set()
                for j in range(i):
                    prev_onset = onsets[j]
                    if prev_onset >= onset:
                        break
                    for midi, off_end in notes_by_onset[prev_onset]:
                        if off_end > onset:
                            active.add(midi)

                # 仅发新音，延续音由前次 trigger 的 release 自然衰减
                new_midis: set = set()
                max_dur = 0.0
                for midi, off_end in notes_by_onset[onset]:
                    if midi not in active:
                        new_midis.add(midi)
                        max_dur = max(max_dur, off_end - onset)

                if new_midis:
                    events.append(
                        {"t": round(onset, 6), "d": round(max_dur, 6), "midis": sorted(new_midis)}
                    )

            parts_events.append(events)

        return parts_events
    except Exception as e:  # noqa: BLE001
        log.error("build_timeline failed: %s", str(e))
        log.exception("build_timeline failed details")
        return None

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
        musicxml = eng.transcribe(image_paths, job_output)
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
    _write_metadata(job_id, len(image_paths), filenames)
    timeline = _build_timeline(musicxml)
    return JSONResponse(
        {
            "job_id": job_id,
            "engine": "audiveris",
            "pages": len(image_paths),
            "musicxml_url": rel_url,
            "events": timeline,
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
    if output_dir.is_dir():
        # Audiveris 会为每页生成 page_XXX_processed.mxl
        completed = sum(1 for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mxl")
        logs = sorted(
            (p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() == ".log"),
            key=lambda p: p.stat().st_mtime,
        )
        if logs:
            last_log = logs[-1]
            m = re.search(r"page_(\d+)", last_log.name)
            if m:
                try:
                    current_page = int(m.group(1))
                except ValueError:
                    current_page = 0

    if last_log and last_log.exists():
        try:
            with open(last_log, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 4096))
                tail = f.read().decode("utf-8", errors="replace")
            for line in reversed(tail.splitlines()):
                m = re.search(r"StepMonitoring\.java:\d+\s*\|\s*(\w+)", line)
                if m:
                    stage = m.group(1)
                    break
        except OSError:
            pass

    done = (output_dir / "score.musicxml").exists()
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
    return {
        **meta,
        "engine": "audiveris",
        "events": _build_timeline(musicxml),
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
