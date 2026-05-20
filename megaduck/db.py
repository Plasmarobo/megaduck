from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import aiosqlite


SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    name TEXT,
    size INTEGER,
    bytes_done INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',  -- queued|active|paused|done|error
    error TEXT,
    dest_path TEXT,
    meta_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    download_id INTEGER NOT NULL REFERENCES downloads(id) ON DELETE CASCADE,
    offset INTEGER NOT NULL,
    length INTEGER NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    UNIQUE (download_id, offset)
);
CREATE INDEX IF NOT EXISTS idx_chunks_dl ON chunks(download_id);
"""


class DB:
    def __init__(self, path: Path):
        self.path = path

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript(SCHEMA)
            await db.commit()

    async def add_download(self, url: str, meta: dict[str, Any] | None = None) -> int:
        now = time.time()
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "INSERT INTO downloads(url, meta_json, created_at, updated_at) VALUES(?,?,?,?)",
                (url, json.dumps(meta or {}), now, now),
            )
            await db.commit()
            return cur.lastrowid  # type: ignore[return-value]

    async def update_download(self, dl_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        async with aiosqlite.connect(self.path) as db:
            await db.execute(f"UPDATE downloads SET {cols} WHERE id=?", (*fields.values(), dl_id))
            await db.commit()

    async def list_downloads(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM downloads ORDER BY id DESC")
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_download(self, dl_id: int) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM downloads WHERE id=?", (dl_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def delete_download(self, dl_id: int) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM downloads WHERE id=?", (dl_id,))
            await db.commit()

    async def replace_chunks(self, dl_id: int, chunks: list[tuple[int, int]]) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM chunks WHERE download_id=?", (dl_id,))
            await db.executemany(
                "INSERT INTO chunks(download_id, offset, length) VALUES(?,?,?)",
                [(dl_id, off, length) for off, length in chunks],
            )
            await db.commit()

    async def get_chunks(self, dl_id: int) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM chunks WHERE download_id=? ORDER BY offset", (dl_id,)
            )
            return [dict(r) for r in await cur.fetchall()]

    async def mark_chunk_done(self, chunk_id: int) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE chunks SET done=1 WHERE id=?", (chunk_id,))
            await db.commit()
