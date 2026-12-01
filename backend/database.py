"""SQLite persistence for HP/CC code requests."""
from __future__ import annotations

import aiosqlite
from pathlib import Path
from typing import Optional

DB_PATH = Path(__file__).resolve().parent.parent / "code_requests.db"

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS code_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    rna_no      TEXT NOT NULL,
    request_type TEXT NOT NULL,          -- 'HAPPINESS' or 'CANCEL'
    group_name  TEXT,
    sender_text TEXT,
    status      TEXT NOT NULL DEFAULT 'PENDING',
    error       TEXT,
    created_at  REAL NOT NULL DEFAULT (unixepoch('now')),
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_cr_status   ON code_requests(status);
CREATE INDEX IF NOT EXISTS idx_cr_rna      ON code_requests(rna_no);
"""


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH, timeout=15.0) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.executescript(CREATE_SQL)
        await db.commit()


async def recover_stale_running() -> int:
    """Reset any rows stuck in RUNNING from a prior crash/restart back to PENDING."""
    async with aiosqlite.connect(DB_PATH, timeout=15.0) as db:
        cur = await db.execute(
            "UPDATE code_requests SET status='PENDING' WHERE status='RUNNING'"
        )
        await db.commit()
        return cur.rowcount or 0


async def upsert_request(
    rna_no: str,
    request_type: str,
    group_name: Optional[str],
    sender_text: Optional[str],
) -> dict:
    """Insert if not already pending/running/recently done; return row dict and whether it's new."""
    async with aiosqlite.connect(DB_PATH, timeout=15.0) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        # De-duplicate: same RNA + type already in PENDING or RUNNING, or DONE within 10 min → skip
        async with db.execute(
            """
            SELECT id, status FROM code_requests
            WHERE rna_no=? AND request_type=?
              AND (status IN ('PENDING','RUNNING') OR (status='DONE' AND completed_at > unixepoch('now') - 600))
            ORDER BY id DESC LIMIT 1
            """,
            (rna_no, request_type),
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            await db.commit()
            return {"created": False, "id": existing["id"], "status": existing["status"]}

        async with db.execute(
            "INSERT INTO code_requests (rna_no, request_type, group_name, sender_text) VALUES (?,?,?,?)",
            (rna_no, request_type, group_name, sender_text),
        ) as cur:
            row_id = cur.lastrowid
        await db.commit()
        return {"created": True, "id": row_id, "status": "PENDING"}


async def get_next_pending() -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH, timeout=15.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM code_requests WHERE status='PENDING' ORDER BY created_at ASC, id ASC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None


async def set_status(row_id: int, status: str, error: Optional[str] = None) -> None:
    async with aiosqlite.connect(DB_PATH, timeout=15.0) as db:
        if status in ("DONE", "FAILED", "BLOCKED"):
            await db.execute(
                "UPDATE code_requests SET status=?, error=?, completed_at=unixepoch('now') WHERE id=?",
                (status, error, row_id),
            )
        else:
            await db.execute(
                "UPDATE code_requests SET status=?, error=? WHERE id=?",
                (status, error, row_id),
            )
        await db.commit()


async def list_requests(limit: int = 50) -> list[dict]:
    async with aiosqlite.connect(DB_PATH, timeout=15.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM code_requests ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]
