"""
Conditional database operations for idempotent document processing.

Every write uses WHERE status = 'PROCESSING' (or WHERE processing_started_at IS NULL)
so that duplicate task executions are harmless — a second run simply touches 0 rows.
"""
import logging
from datetime import datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.document import Document

logger = logging.getLogger(__name__)


def claim_started(db: Session, document_id: str) -> bool:
    """
    Set processing_started_at exactly once (WHERE it is currently NULL).
    Returns True if this invocation was the one to set it, False if already set.
    """
    result = db.execute(
        update(Document)
        .where(Document.id == document_id, Document.processing_started_at.is_(None))
        .values(processing_started_at=datetime.utcnow())
    )
    db.commit()
    return result.rowcount > 0


def finalize_document(
    db: Session,
    document_id: str,
    status: str,
    processing_completed_at: datetime,
    result_json: Any = None,
    field_metadata_json: Any = None,
) -> bool:
    """
    Transition the document to DONE or FAILED only if it is still PROCESSING.
    Returns True if the update was applied, False if a duplicate beat us to it.
    """
    values: dict[str, Any] = {
        "status": status,
        "processing_completed_at": processing_completed_at,
    }
    if result_json is not None:
        values["result_json"] = result_json
    if field_metadata_json is not None:
        values["field_metadata_json"] = field_metadata_json

    result = db.execute(
        update(Document)
        .where(Document.id == document_id, Document.status == "PROCESSING")
        .values(**values)
    )
    db.commit()

    applied = result.rowcount > 0
    if applied:
        logger.info(
            "task.applied_update | document_id=%s status=%s", document_id, status
        )
    else:
        logger.info(
            "task.skipped_duplicate | document_id=%s intended_status=%s",
            document_id,
            status,
        )
    return applied


def update_retry_count(db: Session, document_id: str, retry_count: int) -> None:
    """
    Persist the current retry count only if the document is still PROCESSING.
    Silently no-ops if a duplicate already finalized the document.
    """
    db.execute(
        update(Document)
        .where(Document.id == document_id, Document.status == "PROCESSING")
        .values(retry_count=retry_count)
    )
    db.commit()


def apply_verification(
    db: Session,
    document_id: str,
    result_json: dict,
    updated_at: datetime,
    original_result_json: Any = None,
    changes_json: Any = None,
    field_metadata_json: Any = None,
) -> bool:
    """
    Apply a human correction and transition the document to VERIFIED.
    Valid only when the current status is DONE or VERIFIED (not PROCESSING/FAILED).

    original_result_json is written only on the first correction (when the caller
    passes it); subsequent patches leave it untouched to preserve the AI output.

    changes_json and field_metadata_json are always overwritten — they reflect the
    cumulative state relative to the original AI output after all human edits.

    Returns True if the update was applied, False if the document was in an
    incompatible state (concurrent modification guard).
    """
    values: dict[str, Any] = {
        "status": "VERIFIED",
        "result_json": result_json,
        "updated_at": updated_at,
        "version": Document.version + 1,  # atomic increment — DB evaluates this expression
    }
    if original_result_json is not None:
        values["original_result_json"] = original_result_json
    if changes_json is not None:
        values["changes_json"] = changes_json
    if field_metadata_json is not None:
        values["field_metadata_json"] = field_metadata_json

    result = db.execute(
        update(Document)
        .where(
            Document.id == document_id,
            Document.status.in_(["DONE", "VERIFIED"]),
        )
        .values(**values)
    )
    db.commit()
    return result.rowcount > 0
