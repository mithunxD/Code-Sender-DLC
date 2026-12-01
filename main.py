"""
Code_Sender_DLC — FastAPI backend (port 8001).

Receives HP/Cancel code requests from WhatsAppWatcher.core.user.js,
queues them, and drives a second Chrome (CDP port 9223) to send them
via GSFS Nexacro portal.
"""
from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend import database as db
from backend.worker import worker, GSFSBlockedError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)

# ── Queue processor ───────────────────────────────────────────────────────────

_queue_task: Optional[asyncio.Task] = None


async def _process_queue() -> None:
    """Background task: drain PENDING requests one at a time."""
    while True:
        try:
            req = await db.get_next_pending()
            if req is None:
                await asyncio.sleep(2)
                continue

            row_id = req["id"]
            rna_no = req["rna_no"]
            request_type = req["request_type"]

            await db.set_status(row_id, "RUNNING")
            logger.info("[Queue] Processing %s %s (id=%s)", request_type, rna_no, row_id)

            try:
                await worker.send_code(rna_no, request_type)
                await db.set_status(row_id, "DONE")
                logger.info("[Queue] Done %s %s", request_type, rna_no)
            except asyncio.CancelledError:
                await db.set_status(row_id, "PENDING", "Interrupted by shutdown")
                raise
            except GSFSBlockedError as e:
                await db.set_status(row_id, "BLOCKED", str(e))
                logger.warning("[Queue] Blocked %s %s — %s", request_type, rna_no, e)
            except Exception as e:
                await db.set_status(row_id, "FAILED", str(e))
                logger.error("[Queue] Failed %s %s — %s", request_type, rna_no, e)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("[Queue] Processor error: %s", e)
            await asyncio.sleep(5)


# ── App lifecycle ─────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _queue_task
    await db.init_db()
    recovered = await db.recover_stale_running()
    if recovered:
        logger.warning("[CodeSenderDLC] Recovered %d stale RUNNING row(s) to PENDING", recovered)
    _queue_task = asyncio.create_task(_process_queue())
    logger.info("[CodeSenderDLC] Backend started on port 8001")
    yield
    if _queue_task:
        _queue_task.cancel()
        try:
            await _queue_task
        except asyncio.CancelledError:
            pass
    if hasattr(worker, "close"):
        try:
            await worker.close()
        except Exception:
            pass


app = FastAPI(title="Code Sender DLC", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_pna_headers(request: Request, call_next):
    response = await call_next(request)
    if request.headers.get("access-control-request-private-network"):
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


# ── Pydantic Models ───────────────────────────────────────────────────────────

class CodeRequestIn(BaseModel):
    rna_no: str
    request_type: str          # 'HAPPINESS' or 'CANCEL'
    group_name: Optional[str] = None
    sender_text: Optional[str] = None


# ── Routes ────────────────────────────────────────────────────────────────────

@app.post("/api/code-requests")
async def receive_code_request(body: CodeRequestIn):
    rna = body.rna_no.strip().upper()
    req_type = body.request_type.strip().upper()

    if not re.fullmatch(r"RNA\d{12}", rna):
        raise HTTPException(400, detail=f"Invalid rna_no (expected RNA + 12 digits): {body.rna_no!r}")
    if req_type not in ("HAPPINESS", "CANCEL"):
        raise HTTPException(400, detail=f"Invalid request_type: {body.request_type!r}")

    result = await db.upsert_request(rna, req_type, body.group_name, body.sender_text)
    return result


@app.get("/api/status")
async def get_status():
    pending = await db.list_requests(100)
    pending_count = sum(1 for r in pending if r["status"] == "PENDING")
    return {
        "worker": worker.state.to_dict(),
        "queue_pending": pending_count,
    }


@app.get("/api/queue")
async def get_queue(limit: int = Query(50, ge=1, le=500)):
    return await db.list_requests(limit)
