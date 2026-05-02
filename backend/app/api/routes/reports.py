"""
Monthly report endpoints.

Live (synchronous):
    GET /reports/monthly       — streaming CSV (server-side cursor, one row at a time)
    GET /reports/monthly/pdf   — PDF summary (built in-memory, returned as bytes)

Async (background task):
    POST /reports/monthly/generate   — enqueue Celery task, returns task_id
    GET  /reports/{task_id}/status   — Celery task state
    GET  /reports/{task_id}/download — serve the generated file once the task is SUCCESS
"""
import csv
import io
import logging
import os
import time

from celery.result import AsyncResult
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
import redis as redis_lib
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_optional_current_user
from app.core.celery_app import celery_app
from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.models.document import Document
from app.models.credits_ledger import CreditLedger
from app.models.user import User
from app.services.auth_service import create_report_download_token, decode_report_download_token
from app.services.report_service import (
    _EXPORTABLE_STATUSES,
    _safe_total,
    apply_report_statement_timeout,
    build_pdf,
    count_rows,
    fetch_rows,
    get_credits_used,
    month_bounds,
)
from app.worker.report_tasks import generate_report

logger = logging.getLogger(__name__)
router = APIRouter()


# ── CSV streaming ─────────────────────────────────────────────────────────────

def _csv_stream(user_id, year: int, month: int):
    """
    Generator that owns its own database session so the connection stays open
    for the entire duration of the HTTP stream.

    Technique:
    - execution_options(stream_results=True) asks psycopg2 for a server-side
      (named) cursor so PostgreSQL sends rows in chunks rather than all at once.
    - yield_per(1000) controls how many rows SQLAlchemy buffers per round-trip.
    - A single StringIO buffer is reused (seek+truncate) — peak memory is one
      row's worth of CSV text, not the whole dataset.

    Credits are queried after all document rows so they share the same session
    and are accurate to the moment the stream started.
    """
    db = SessionLocal()
    query = None
    stream_delay_s = max(settings.CSV_STREAM_DELAY_MS, 0) / 1000.0
    try:
        start, end = month_bounds(year, month)
        buf = io.StringIO()
        writer = csv.writer(buf)

        # Header + UTF-8 BOM (Excel compatibility)
        buf.write("﻿")
        writer.writerow(["document_id", "created_at", "merchant", "total", "items_count", "status"])
        yield buf.getvalue()
        if stream_delay_s > 0:
            time.sleep(stream_delay_s)

        apply_report_statement_timeout(db)
        query = (
            db.query(Document.id, Document.created_at, Document.result_json, Document.status)
            .filter(
                Document.user_id == user_id,
                Document.status.in_(_EXPORTABLE_STATUSES),
                Document.created_at >= start,
                Document.created_at < end,
            )
            .order_by(Document.created_at)
            .execution_options(stream_results=True)
            .yield_per(1000)
        )

        total_docs = 0
        total_amount = 0.0

        for doc_id, created_at, result_json, status in query:
            buf.seek(0)
            buf.truncate(0)
            rj = result_json or {}
            items = rj.get("items", [])
            total_amount += _safe_total(rj)
            total_docs += 1
            writer.writerow([
                str(doc_id),
                created_at.isoformat(),
                rj.get("merchant", ""),
                rj.get("total", ""),
                len(items) if isinstance(items, list) else 0,
                status,
            ])
            yield buf.getvalue()
            if stream_delay_s > 0:
                time.sleep(stream_delay_s)

        # Query credits within the same session (same point-in-time view)
        credits_used = get_credits_used(db, user_id, year, month)

        # Summary footer
        for row in [
            [],
            ["TOTAL DOCUMENTS", total_docs],
            ["TOTAL AMOUNT", f"{total_amount:.2f}"],
            ["CREDITS USED", credits_used],
        ]:
            buf.seek(0)
            buf.truncate(0)
            writer.writerow(row)
            yield buf.getvalue()
            if stream_delay_s > 0:
                time.sleep(stream_delay_s)

    except GeneratorExit:
        logger.info("report.csv.client_disconnected | user_id=%s year=%d month=%d", user_id, year, month)
        if query is not None:
            query.session.close()
        db.close()
        raise
    except Exception:
        if query is not None:
            query.session.close()
        db.close()
        raise

    finally:
        db.close()


# ── Live endpoints ────────────────────────────────────────────────────────────

@router.get("/monthly")
def monthly_csv(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """
    Stream a CSV file row by row using a server-side PostgreSQL cursor.
    The get_db session is only used for authentication; the CSV generator
    opens its own session that lives for the full duration of the stream.
    """
    logger.info(
        "report.csv | user_id=%s year=%d month=%d",
        current_user.id, year, month,
    )
    filename = f"report-{year:04d}-{month:02d}.csv"
    return StreamingResponse(
        _csv_stream(current_user.id, year, month),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/monthly/pdf")
def monthly_pdf(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    rows = fetch_rows(db, current_user.id, year, month)
    credits_used = get_credits_used(db, current_user.id, year, month)
    logger.info(
        "report.pdf | user_id=%s year=%d month=%d rows=%d credits_used=%d",
        current_user.id, year, month, len(rows), credits_used,
    )
    filename = f"report-{year:04d}-{month:02d}.pdf"
    return Response(
        content=build_pdf(current_user.email, year, month, rows, credits_used),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Async endpoints ───────────────────────────────────────────────────────────

@router.post("/monthly/generate", status_code=202)
def generate_monthly_report(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    fmt: str = Query(default="csv", pattern="^(csv|pdf)$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """
    Enqueue a background Celery task to generate the report.
    Returns immediately with a task_id that can be polled via /status and /download.
    """
    redis_client = redis_lib.from_url(
        settings.REDIS_URL,
        socket_connect_timeout=2,
        decode_responses=True,
    )
    rate_key = f"rate:report_generate:{current_user.id}"
    requests = redis_client.incr(rate_key)
    if requests == 1:
        redis_client.expire(rate_key, 60)
    if requests > settings.REPORT_GENERATE_RATE_LIMIT_PER_MIN:
        raise HTTPException(status_code=429, detail="Report generation rate limit exceeded.")

    active_task_key = f"report:active_task:{current_user.id}"
    existing_task_id = redis_client.get(active_task_key)
    if existing_task_id:
        existing_state = AsyncResult(existing_task_id, app=celery_app).state
        if existing_state in ("PENDING", "STARTED"):
            return {"task_id": existing_task_id, "status": existing_state}

    total_rows = count_rows(db, current_user.id, year, month)
    if total_rows > settings.MAX_EXPORT_ROWS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Report is too large ({total_rows} rows). "
                f"Maximum allowed is {settings.MAX_EXPORT_ROWS} rows."
            ),
        )

    task = generate_report.delay(
        str(current_user.id), current_user.email, year, month, fmt,
    )
    logger.info(
        "report.enqueued | task_id=%s user_id=%s year=%d month=%d fmt=%s",
        task.id, current_user.id, year, month, fmt,
    )
    redis_client.setex(active_task_key, 24 * 3600, task.id)
    return {"task_id": task.id, "status": "PENDING"}


@router.get("/{task_id}/status")
def report_status(
    task_id: str,
    include_download_token: bool = Query(default=False),
    _: User = Depends(get_current_user),
) -> dict:
    """Return task state and progress metadata for the given task_id."""
    result = AsyncResult(task_id, app=celery_app)
    payload = {
        "status": result.state,
        "ready": result.state == "SUCCESS",
    }

    meta = result.info if isinstance(result.info, dict) else None
    if meta:
        total_rows = meta.get("total_rows")
        processed_rows = meta.get("processed_rows")
        if isinstance(total_rows, int) and total_rows >= 0:
            payload["progress"] = {
                "total_rows": total_rows,
                "processed_rows": processed_rows if isinstance(processed_rows, int) else 0,
            }

    if result.state == "SUCCESS" and isinstance(result.result, dict):
        payload["progress"] = {
            "total_rows": result.result.get("total_rows", 0),
            "processed_rows": result.result.get("processed_rows", 0),
        }
        payload["filename"] = result.result.get("filename")
        payload["checksum"] = result.result.get("checksum")
        if include_download_token and result.result.get("filename") and result.result.get("user_id"):
            payload["download_token"] = create_report_download_token(
                user_id=result.result["user_id"],
                filename=result.result["filename"],
            )

    return payload


@router.get("/{task_id}/download")
def download_report(
    task_id: str,
    token: str | None = Query(default=None),
    current_user: User | None = Depends(get_optional_current_user),
) -> FileResponse:
    """
    Serve the generated report file.

    Security:
    - Returns 202 while the task is still running.
    - Returns 500 if the task failed.
    - Verifies that the task result's user_id matches the caller — prevents
      a user from downloading another user's report by guessing a task_id.
    - Checks the file path is inside REPORT_DIR (path traversal guard).
    """
    result = AsyncResult(task_id, app=celery_app)

    if result.state == "PENDING":
        raise HTTPException(status_code=202, detail="Report is still being generated.")
    if result.state in ("STARTED", "RETRY"):
        raise HTTPException(status_code=202, detail=f"Report status: {result.state}.")
    if result.state == "FAILURE":
        raise HTTPException(status_code=500, detail="Report generation failed.")
    if result.state != "SUCCESS":
        raise HTTPException(status_code=202, detail=f"Report status: {result.state}.")

    info = result.result  # {"filename": ..., "media_type": ..., "user_id": ...}
    token_user_id = None
    if token:
        try:
            token_payload = decode_report_download_token(token)
            token_user_id = str(token_payload.get("sub"))
            token_filename = token_payload.get("filename")
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid or expired download token.")

        if token_filename != info.get("filename") or token_user_id != info.get("user_id"):
            raise HTTPException(status_code=403, detail="Access denied.")
    elif current_user is None:
        raise HTTPException(status_code=401, detail="Authentication required.")

    if current_user is not None and info.get("user_id") != str(current_user.id):
        raise HTTPException(status_code=403, detail="Access denied.")

    safe_dir = os.path.abspath(settings.REPORT_DIR)
    file_path = os.path.abspath(os.path.join(safe_dir, info["filename"]))
    if not file_path.startswith(safe_dir + os.sep):
        raise HTTPException(status_code=403, detail="Access denied.")
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Report file not found.")

    return FileResponse(
        file_path,
        media_type=info["media_type"],
        filename=f'report-{info["year"]:04d}-{info["month"]:02d}.{info["fmt"]}',
        headers={
            "Content-Disposition": (
                f'attachment; filename="report-{info["year"]:04d}-{info["month"]:02d}.{info["fmt"]}"'
            )
        },
    )
