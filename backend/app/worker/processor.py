import json
import logging
from datetime import datetime

from app.core.celery_app import celery_app
from app.core.database import SessionLocal
from app.models.document import Document
from app.services.ai_service import AIExtractionError, build_field_metadata, extract_receipt_data
from app.worker import repository

logger = logging.getLogger(__name__)

# 2 retries = 3 total attempts (attempt 1, retry 1, retry 2)
_MAX_RETRIES = 2
_TOTAL_ATTEMPTS = _MAX_RETRIES + 1


@celery_app.task(
    bind=True,
    max_retries=_MAX_RETRIES,
    name="app.worker.process_document",
)
def process_document(self, document_id: str, file_path: str, mime_type: str) -> None:
    """Celery task: AI extraction with idempotency, retries, and backoff.

    Idempotency guarantee: every DB write is conditional on status = 'PROCESSING'.
    A duplicate invocation that arrives after completion touches 0 rows and exits.

    Retry schedule (countdown seconds):
      attempt 1 fails → retry after 2 s
      attempt 2 fails → retry after 4 s
      attempt 3 fails → status = FAILED
    """
    current_attempt = self.request.retries + 1
    logger.info(
        "worker.start | document_id=%s attempt=%d/%d file=%s",
        document_id, current_attempt, _TOTAL_ATTEMPTS, file_path,
    )

    db = SessionLocal()
    try:
        document = db.query(Document).filter(Document.id == document_id).first()
        if not document:
            logger.error("worker.not_found | document_id=%s", document_id)
            return

        # Idempotency guard 
        # If a previous invocation already finished, skip without modifying anything.
        if document.status != "PROCESSING":
            logger.info(
                "task.skipped_duplicate | document_id=%s current_status=%s",
                document_id, document.status,
            )
            return

        # Set processing_started_at exactly once across all invocations.
        repository.claim_started(db, document_id)
        db.refresh(document)
        started_at = document.processing_started_at  # always set after claim_started

        try:
            result = extract_receipt_data(file_path, mime_type)

            # Verify the result is JSON-serializable before storing.
            try:
                json.dumps(result)
            except (TypeError, ValueError) as exc:
                raise AIExtractionError(f"AI result is not JSON-serializable: {exc}") from exc

            completed_at = datetime.utcnow()
            duration = (completed_at - started_at).total_seconds()

            repository.finalize_document(
                db, document_id,
                status="DONE",
                result_json=result,
                processing_completed_at=completed_at,
                field_metadata_json=build_field_metadata(result),
            )
            logger.info(
                "worker.success | document_id=%s attempt=%d/%d duration_s=%.2f",
                document_id, current_attempt, _TOTAL_ATTEMPTS, duration,
            )

        except Exception as exc:
            repository.update_retry_count(db, document_id, retry_count=current_attempt)

            if self.request.retries < self.max_retries:
                countdown = 2 ** current_attempt  # 2 s, 4 s
                logger.warning(
                    "worker.retry | document_id=%s attempt=%d/%d countdown_s=%d reason=%s",
                    document_id, current_attempt, _TOTAL_ATTEMPTS, countdown, exc,
                )
                raise self.retry(exc=exc, countdown=countdown)
            else:
                completed_at = datetime.utcnow()
                duration = (completed_at - started_at).total_seconds()
                repository.finalize_document(
                    db, document_id,
                    status="FAILED",
                    processing_completed_at=completed_at,
                )
                logger.error(
                    "worker.failed | document_id=%s attempts=%d duration_s=%.2f error=%s",
                    document_id, _TOTAL_ATTEMPTS, duration, exc,
                    exc_info=True,
                )

    finally:
        db.close()
