"""SQLite persistence for recognition history."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
SONGS_DIR = DATA_DIR / "songs"
DB_PATH = DATA_DIR / "history.db"


def _conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SONGS_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    with _conn() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS songs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                progress REAL NOT NULL DEFAULT 0.0,
                message TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                page_count INTEGER NOT NULL DEFAULT 0,
                pages_json TEXT NOT NULL DEFAULT '[]',
                measures INTEGER NOT NULL DEFAULT 0,
                flagged_count INTEGER NOT NULL DEFAULT 0,
                duration REAL NOT NULL DEFAULT 0.0,
                tempo REAL NOT NULL DEFAULT 90.0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        # If the server was restarted mid-job, mark stale running jobs as interrupted
        con.execute(
            "UPDATE songs SET status='error', error='识别被中断，请重新识别' WHERE status IN ('pending', 'running')"
        )


def create_song(title: str, page_filenames: list[str]) -> dict:
    sid = uuid.uuid4().hex[:12]
    now = time.time()
    with _conn() as con:
        con.execute(
            """
            INSERT INTO songs (id, title, status, progress, message, page_count, pages_json, created_at, updated_at)
            VALUES (?, ?, 'pending', 0.0, '排队等待识别...', ?, ?, ?, ?)
            """,
            (sid, title, len(page_filenames), json.dumps(page_filenames, ensure_ascii=False), now, now),
        )
    return get_song(sid)


def update_song(sid: str, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [sid]
    with _conn() as con:
        con.execute(f"UPDATE songs SET {cols} WHERE id=?", vals)


def get_song(sid: str) -> dict | None:
    with _conn() as con:
        row = con.execute("SELECT * FROM songs WHERE id=?", (sid,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["pages"] = json.loads(d.pop("pages_json", "[]"))
    return d


def list_songs(query: str = "") -> list[dict]:
    with _conn() as con:
        if query.strip():
            q = f"%{query.strip()}%"
            rows = con.execute(
                "SELECT * FROM songs WHERE title LIKE ? ORDER BY created_at DESC", (q,)
            ).fetchall()
        else:
            rows = con.execute("SELECT * FROM songs ORDER BY created_at DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["pages"] = json.loads(d.pop("pages_json", "[]"))
        out.append(d)
    return out


def delete_song(sid: str) -> bool:
    with _conn() as con:
        cur = con.execute("DELETE FROM songs WHERE id=?", (sid,))
    return cur.rowcount > 0


def song_dir(sid: str) -> Path:
    return SONGS_DIR / sid
