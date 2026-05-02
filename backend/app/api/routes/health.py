import logging

import redis as redis_lib
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import case, func, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models.document import Document
from app.schemas.health import HealthResponse, MetricsResponse, ReadyResponse
from app.services.report_metrics import fetch_report_metrics
from app.services.user_metrics import fetch_users_deleted_count

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/health", response_model=HealthResponse)
def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        db_status = "reachable"
        http_status = 200
    except Exception as exc:
        logger.error("health.db_unreachable | error=%s", exc)
        db_status = "unreachable"
        http_status = 503

    logger.info("health.check | database=%s", db_status)
    payload = {
        "status": "ok" if http_status == 200 else "degraded",
        "database": db_status,
    }
    return JSONResponse(status_code=http_status, content=payload)


@router.get("/ready", response_model=ReadyResponse)
def readiness_check(db: Session = Depends(get_db)):
    """
    Deep readiness probe — verifies both PostgreSQL and Redis are reachable.
    Returns 200 only when all dependencies are healthy; 503 otherwise.
    """
    db_status = "ok"
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        db_status = f"error: {exc}"

    redis_status = "ok"
    try:
        r = redis_lib.from_url(settings.REDIS_URL, socket_connect_timeout=2)
        r.ping()
    except Exception as exc:
        redis_status = f"error: {exc}"

    ready = db_status == "ok" and redis_status == "ok"
    http_status = 200 if ready else 503

    logger.info("ready.check | db=%s redis=%s ready=%s", db_status, redis_status, ready)
    return JSONResponse(
        status_code=http_status,
        content={"ready": ready, "database": db_status, "redis": redis_status},
    )


@router.get("/metrics", response_model=MetricsResponse)
def get_metrics(db: Session = Depends(get_db)):
    # Single query for all status counts.
    row = db.query(
        func.count().label("total"),
        func.count(case((Document.status == "PROCESSING", 1))).label("processing_count"),
        func.count(case((Document.status == "DONE", 1))).label("success_count"),
        func.count(case((Document.status == "VERIFIED", 1))).label("verified_count"),
        func.count(case((Document.status == "FAILED", 1))).label("failed_count"),
    ).one()

    # Average processing time for successfully completed documents only.
    avg_seconds = db.query(
        func.avg(
            func.extract("epoch", Document.processing_completed_at)
            - func.extract("epoch", Document.processing_started_at)
        )
    ).filter(
        Document.status == "DONE",
        Document.processing_started_at.isnot(None),
        Document.processing_completed_at.isnot(None),
    ).scalar()

    # Retry distribution: count of documents at each retry level.
    retry_rows = (
        db.query(Document.retry_count, func.count().label("count"))
        .group_by(Document.retry_count)
        .all()
    )
    retry_distribution: dict[int, int] = {r.retry_count: r.count for r in retry_rows}

    # Approximate Celery queue depth from Redis (default queue key is "celery").
    queue_depth: int | None = None
    try:
        r = redis_lib.from_url(settings.REDIS_URL, socket_connect_timeout=2)
        queue_depth = r.llen("celery")
    except Exception as exc:
        logger.warning("metrics.redis_unreachable | error=%s", exc)

    report_metrics = fetch_report_metrics()
    users_deleted_count = fetch_users_deleted_count()

    return MetricsResponse(
        total_documents=row.total,
        processing_count=row.processing_count,
        success_count=row.success_count,
        verified_count=row.verified_count,
        failed_count=row.failed_count,
        avg_processing_time_s=round(float(avg_seconds), 2) if avg_seconds else None,
        retry_distribution=retry_distribution,
        queue_depth=queue_depth,
        reports_generated_count=report_metrics["reports_generated_count"],
        reports_failed_count=report_metrics["reports_failed_count"],
        avg_generation_time=report_metrics["avg_generation_time"],
        avg_rows_per_report=report_metrics["avg_rows_per_report"],
        users_deleted_count=users_deleted_count,
    )
