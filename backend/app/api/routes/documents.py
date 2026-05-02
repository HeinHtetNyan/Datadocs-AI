import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Response, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.document import Document
from app.models.user import User
from app.schemas.document import DocumentPatchRequest, DocumentResponse, DocumentUploadResponse
from app.services import correction_service
from app.services.auth_service import deduct_credit
from app.services.file_service import (
    prepare_upload_path,
    read_upload,
    validate_file_type,
    write_upload,
)
from app.worker import repository
from app.worker.processor import process_document

logger = logging.getLogger(__name__)
router = APIRouter()

# Statuses from which a human correction is allowed.
_CORRECTABLE_STATUSES = {"DONE", "VERIFIED"}


def _assert_document_access(document: Document, user: User) -> None:
    """Raise 403 if the user does not own the document (admins bypass the check)."""
    if user.role == "ADMIN":
        return
    if document.user_id is None or document.user_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied.")


def _document_etag(document: Document) -> str:
    """ETag derived from the version counter — changes on every successful PATCH."""
    return str(document.version)


def _duplicate_response(doc: Document) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={
            "id": str(doc.id),
            "filename": doc.filename,
            "status": doc.status,
            "version": doc.version,
            "source_file_hash": doc.source_file_hash,
            "created_at": doc.created_at.isoformat(),
            "duplicate": True,
        },
    )


@router.post("/upload", response_model=DocumentUploadResponse, status_code=202)
async def upload_document(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    response: Response = None,
) -> Document:
    logger.info(
        "upload.received | filename=%s content_type=%s user_id=%s credits=%d",
        file.filename, file.content_type, current_user.id, current_user.credits,
    )

    validate_file_type(file)

    # Check credits before any disk/DB work — fail fast for users with no credits.
    if current_user.credits <= 0:
        raise HTTPException(status_code=402, detail="Insufficient credits.")

    # Read and hash before touching disk.
    content, gemini_mime, file_hash = await read_upload(file)

    # Fast-path pre-check: handles the common "user re-uploading" case without
    # any disk I/O or INSERT attempt. Duplicate uploads are free (no credit deducted).
    existing = db.query(Document).filter(Document.source_file_hash == file_hash).first()
    if existing:
        logger.info(
            "upload.duplicate_detected | path=pre_check hash=%s existing_id=%s status=%s",
            file_hash, existing.id, existing.status,
        )
        return _duplicate_response(existing)

    # Generate the destination path before the INSERT so the Document row can
    # reference it immediately — no file is written to disk yet.
    unique_filename, file_path = prepare_upload_path(file.content_type)

    try:
        document = Document(
            filename=unique_filename,
            file_path=file_path,
            source_file_hash=file_hash,
            user_id=current_user.id,
        )
        db.add(document)
        # flush sends the INSERT to the DB engine within the current transaction
        # so we can detect a unique-constraint violation without committing yet.
        db.flush()
    except IntegrityError:
        # A concurrent upload of the same file beat us to the INSERT.
        # Roll back and return the winner's document — no disk write, no task, no credit deducted.
        db.rollback()
        existing = db.query(Document).filter(Document.source_file_hash == file_hash).first()
        logger.info(
            "upload.duplicate_detected | path=post_insert hash=%s existing_id=%s status=%s",
            file_hash, existing.id, existing.status,
        )
        return _duplicate_response(existing)

    # INSERT succeeded — deduct one credit atomically within the same transaction.
    # Both the document row and the credit change commit together or not at all.
    credits_before = current_user.credits
    if not deduct_credit(db, str(current_user.id), str(document.id)):
        # Another concurrent upload consumed the last credit between our fast-fail
        # check above and now — roll back the document INSERT and report the failure.
        db.rollback()
        raise HTTPException(status_code=402, detail="Insufficient credits.")

    db.commit()
    db.refresh(document)

    response.headers["ETag"] = _document_etag(document)

    # Committed — write file and enqueue. Both are idempotent on retry.
    write_upload(content, file_path)
    process_document.delay(str(document.id), file_path, gemini_mime)

    logger.info(
        "upload.enqueued | document_id=%s user_id=%s credits_before=%d credits_after=%d",
        document.id, current_user.id, credits_before, credits_before - 1,
    )
    return document


@router.get("/{document_id}", response_model=DocumentResponse)
def get_document(
    document_id: str,
    db: Session = Depends(get_db),
    response: Response = None,
    current_user: User = Depends(get_current_user),
) -> Document:
    document = db.query(Document).filter(Document.id == document_id).first()
    if not document:
        raise HTTPException(status_code=404, detail="Document not found.")
    _assert_document_access(document, current_user)
    response.headers["ETag"] = _document_etag(document)
    return document


@router.patch("/{document_id}", response_model=DocumentResponse)
def patch_document(
    document_id: str,
    body: DocumentPatchRequest,
    db: Session = Depends(get_db),
    response: Response = None,
    if_match: Optional[str] = Header(default=None, alias="If-Match"),
    current_user: User = Depends(get_current_user),
) -> Document:
    document = db.query(Document).filter(Document.id == document_id).first()
    if not document:
        raise HTTPException(status_code=404, detail="Document not found.")
    _assert_document_access(document, current_user)

    # Optimistic concurrency check — only enforced when the client sends If-Match.
    # 412 Precondition Failed is the correct HTTP status for ETag mismatch (RFC 9110 §13.1).
    if if_match is not None:
        current_etag = _document_etag(document)
        if if_match != current_etag:
            raise HTTPException(
                status_code=412,
                detail=f"Precondition failed: ETag mismatch "
                       f"(sent '{if_match}', current is '{current_etag}'). "
                       "Fetch the latest version and retry.",
            )

    if document.status not in _CORRECTABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Document status is '{document.status}'. "
                "Corrections are only allowed on DONE or VERIFIED documents."
            ),
        )

    # Merge the incoming patch into the existing result (partial update semantics).
    current: dict = document.result_json or {}
    merged: dict = {**current, **body.result_json}

    try:
        correction_service.validate_correction(merged)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # Classify each field in the patch body with normalized value comparison so that
    # formatting differences (whitespace, case, int/float, null vs "") don't produce
    # false "updated" classifications. Original stored values are not affected.
    patch_operations = correction_service.classify_patch_operations(body.result_json, current)

    # Fields effectively changed in this request (added or updated after normalization).
    patch_changed_fields = {k for k, op in patch_operations.items() if op in ("updated", "added")}

    # Preserve the raw AI output on the very first human correction.
    # If original_result_json is already set, pass None so the repository
    # leaves it untouched — the original AI result is never overwritten.
    original_to_store = None if document.original_result_json is not None else current

    # Diff is always computed against the original AI output so changes_json
    # reflects the cumulative human correction regardless of how many patches
    # have been applied.
    ai_baseline = document.original_result_json if document.original_result_json is not None else current
    changes = correction_service.compute_diff(ai_baseline, merged)

    # Update field-level metadata: all fields that still differ from AI baseline become
    # source="human" so the cumulative correction state stays accurate.
    corrected_fields = set(changes.keys())
    updated_metadata = correction_service.update_field_metadata(
        existing=document.field_metadata_json or {},
        merged_result=merged,
        corrected_fields=corrected_fields,
    )
    total_corrected_count = sum(
        1 for m in updated_metadata.values() if m.get("corrected")
    )

    now = datetime.utcnow()
    applied = repository.apply_verification(
        db,
        document_id,
        result_json=merged,
        updated_at=now,
        original_result_json=original_to_store,
        changes_json=changes if changes else None,
        field_metadata_json=updated_metadata,
    )

    if not applied:
        # The document status changed between our read and the conditional write
        # (e.g. a retry completed concurrently). Ask the client to try again.
        raise HTTPException(
            status_code=409,
            detail="Document state changed concurrently. Please fetch the latest state and retry.",
        )

    logger.info(
        "correction.applied | document_id=%s "
        "patch_corrected_fields=%d total_corrected_fields=%d "
        "changed_fields=%s patch_operations=%s",
        document_id,
        len(patch_changed_fields),
        total_corrected_count,
        sorted(patch_changed_fields),
        patch_operations,
    )

    db.refresh(document)
    response.headers["ETag"] = _document_etag(document)
    return document
