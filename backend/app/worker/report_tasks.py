"""
Background report generation task.
Produces a CSV or PDF file, saves it to REPORT_DIR, and returns enough
metadata for the download endpoint to serve it safely.
"""
import logging
import os
import re
import uuid
import hashlib
from datetime import datetime, timedelta
from time import monotonic

from celery.schedules import schedule
import redis as redis_lib
from app.core.celery_app import celery_app
from app.core.config import settings
from app.core.database import SessionLocal
from app.services.report_service import (
    build_csv_bytes,
    build_pdf,
    count_rows,
    fetch_rows,
    get_credits_used,
)
from app.services.report_metrics import record_report_failed, record_report_generated

logger = logging.getLogger(__name__)
_REPORT_BASENAME_RE = re.compile(r"^report-[A-Za-z0-9_-]+-\d{4}-\d{2}-[a-f0-9]{32}\.(csv|pdf)$")


@celery_app.on_after_configure.connect
def _setup_periodic_cleanup(sender, **kwargs):
    sender.add_periodic_task(
        schedule(run_every=settings.REPORT_CLEANUP_INTERVAL_SECONDS),
        cleanup_old_reports.s(),
        name="cleanup-old-reports",
    )


def _report_dir_size_bytes(report_dir: str) -> int:
    total = 0
    for entry in os.scandir(report_dir):
        if entry.is_file():
            total += entry.stat().st_size
    return total


def _report_file_sha256(path: str) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _clear_active_task_key(user_id: str, task_id: str) -> None:
    try:
        r = redis_lib.from_url(settings.REDIS_URL, socket_connect_timeout=2, decode_responses=True)
        key = f"report:active_task:{user_id}"
        current = r.get(key)
        if current == task_id:
            r.delete(key)
    except Exception as exc:
        logger.warning("report_task.clear_active_key_failed | user_id=%s error=%s", user_id, exc)


@celery_app.task(
    bind=True,
    name="app.worker.generate_report",
    max_retries=0,
    track_started=True,
)
def generate_report(self, user_id: str, email: str, year: int, month: int, fmt: str) -> dict:
    """
    Generate a monthly report file and persist it to REPORT_DIR.

    Returns a dict with the keys needed by the download endpoint:
        filename   — file path relative to REPORT_DIR
        media_type — MIME type for the response
        user_id    — echoed back so the download endpoint can verify ownership
    """
    started_at = monotonic()
    logger.info(
        "report_task.start | task_id=%s user_id=%s year=%d month=%d fmt=%s",
        self.request.id, user_id, year, month, fmt,
    )

    report_dir = os.path.abspath(settings.REPORT_DIR)
    os.makedirs(report_dir, exist_ok=True)

    try:
        db = SessionLocal()
        try:
            total_rows = count_rows(db, user_id, year, month)
            if total_rows > settings.MAX_EXPORT_ROWS:
                raise ValueError(
                    f"Report is too large ({total_rows} rows). "
                    f"Maximum allowed is {settings.MAX_EXPORT_ROWS} rows."
                )

            self.update_state(
                state="STARTED",
                meta={"total_rows": total_rows, "processed_rows": 0},
            )
            rows = fetch_rows(db, user_id, year, month)
            credits_used = get_credits_used(db, user_id, year, month)
        finally:
            db.close()

        unique_id = uuid.uuid4().hex
        base = f"report-{user_id}-{year:04d}-{month:02d}-{unique_id}"

        if fmt == "pdf":
            content = build_pdf(email, year, month, rows, credits_used)
            filename = f"{base}.pdf"
            media_type = "application/pdf"
        else:
            content = build_csv_bytes(rows, credits_used)
            filename = f"{base}.csv"
            media_type = "text/csv"

        max_report_disk_bytes = settings.MAX_REPORT_DISK_MB * 1024 * 1024
        if max_report_disk_bytes > 0:
            current_size = _report_dir_size_bytes(report_dir)
            if current_size >= max_report_disk_bytes:
                cleanup_old_reports()
                current_size = _report_dir_size_bytes(report_dir)
                if current_size >= max_report_disk_bytes:
                    raise RuntimeError(
                        "Insufficient report storage capacity (507). "
                        f"Report directory is at {settings.MAX_REPORT_DISK_MB}MB cap."
                    )

        file_path = os.path.join(report_dir, filename)
        temp_path = f"{file_path}.tmp"
        with open(temp_path, "wb") as fh:
            fh.write(content)
        os.replace(temp_path, file_path)
        checksum = _report_file_sha256(file_path)

        generated_at = datetime.utcnow().isoformat()
        duration_s = monotonic() - started_at
        record_report_generated(duration_seconds=duration_s, rows=len(rows))

        logger.info(
            "report_task.done | task_id=%s filename=%s bytes=%d total_rows=%d",
            self.request.id, filename, len(content), len(rows),
        )
        return {
            "filename": filename,
            "media_type": media_type,
            "user_id": user_id,
            "year": year,
            "month": month,
            "fmt": fmt,
            "total_rows": len(rows),
            "processed_rows": len(rows),
            "generated_at": generated_at,
            "checksum": checksum,
        }
    except Exception:
        record_report_failed()
        raise
    finally:
        _clear_active_task_key(user_id=user_id, task_id=self.request.id)


@celery_app.task(name="app.worker.cleanup_old_reports")
def cleanup_old_reports() -> dict:
    """
    Remove old report files from REPORT_DIR only.
    Touches only names generated by this app and only csv/pdf report files.
    """
    report_dir = os.path.abspath(settings.REPORT_DIR)
    os.makedirs(report_dir, exist_ok=True)

    cutoff = datetime.utcnow() - timedelta(hours=settings.REPORT_RETENTION_HOURS)
    deleted = 0
    scanned = 0

    for entry in os.scandir(report_dir):
        if not entry.is_file():
            continue
        if not _REPORT_BASENAME_RE.match(entry.name):
            continue

        scanned += 1
        try:
            mtime = datetime.utcfromtimestamp(entry.stat().st_mtime)
            if mtime > cutoff:
                continue

            full_path = os.path.abspath(entry.path)
            if not full_path.startswith(report_dir + os.sep):
                continue

            os.remove(full_path)
            deleted += 1
        except FileNotFoundError:
            # Another process may have removed the file first.
            continue

    logger.info(
        "report_cleanup.done | scanned=%d deleted=%d retention_hours=%d",
        scanned, deleted, settings.REPORT_RETENTION_HOURS,
    )
    return {"scanned": scanned, "deleted": deleted}
