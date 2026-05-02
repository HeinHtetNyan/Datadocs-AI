import hashlib
import logging
import os
import pathlib
import re
import uuid

from fastapi import HTTPException, UploadFile

from app.core.config import settings

logger = logging.getLogger(__name__)

# Canonical MIME type → (save extension, Gemini mime_type)
_MIME_META: dict[str, tuple[str, str]] = {
    "image/jpeg": ("jpg", "image/jpeg"),
    "image/png": ("png", "image/png"),
}

# File-extension → expected canonical MIME type (covers .jpg and .jpeg)
_EXT_TO_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}

# Characters that are unsafe in filenames (path separators, null bytes, etc.)
_UNSAFE_CHARS_RE = re.compile(r"[^\w.\- ]")


def validate_file_type(file: UploadFile) -> None:
    """
    Validate MIME type and cross-check against the file extension.
    Raises HTTPException before any bytes are read from disk.
    """
    content_type = (file.content_type or "").lower().split(";")[0].strip()

    if not content_type:
        raise HTTPException(status_code=400, detail="Missing content-type header.")

    if content_type not in _MIME_META:
        raise HTTPException(
            status_code=415,
            detail=(
                f"Unsupported file type '{content_type}'. "
                "Allowed types: image/jpeg, image/png."
            ),
        )

    # Cross-check the declared MIME type against the original filename extension.
    original_name = file.filename or ""
    ext = pathlib.Path(original_name).suffix.lower()
    if ext and ext in _EXT_TO_MIME and _EXT_TO_MIME[ext] != content_type:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Extension '{ext}' does not match declared content-type '{content_type}'."
            ),
        )

    logger.info(
        "file.validated | original=%s content_type=%s",
        _sanitize_for_log(original_name),
        content_type,
    )


async def read_upload(file: UploadFile) -> tuple[bytes, str, str]:
    """
    Read and validate the upload without touching disk.
    Returns (content_bytes, gemini_mime_type, sha256_hex).

    Keeps the duplicate-detection window tight: the caller can check the hash
    against the DB before calling write_upload(), so duplicate files never
    incur a disk write.
    """
    content_type = (file.content_type or "").lower().split(";")[0].strip()
    original_name = _sanitize_for_log(file.filename or "unknown")

    content = await file.read()

    if len(content) == 0:
        logger.warning("file.rejected | reason=empty original=%s", original_name)
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    if len(content) > settings.MAX_FILE_SIZE:
        limit_mb = settings.MAX_FILE_SIZE // (1024 * 1024)
        actual_kb = len(content) // 1024
        logger.warning(
            "file.rejected | reason=too_large original=%s size_kb=%d limit_mb=%d",
            original_name,
            actual_kb,
            limit_mb,
        )
        raise HTTPException(
            status_code=413,
            detail=f"File too large ({actual_kb} KB). Maximum allowed size is {limit_mb} MB.",
        )

    file_hash = hashlib.sha256(content).hexdigest()
    _, gemini_mime = _MIME_META[content_type]

    logger.info(
        "file.read | original=%s size_bytes=%d sha256=%s",
        original_name,
        len(content),
        file_hash,
    )
    return content, gemini_mime, file_hash


def prepare_upload_path(content_type: str) -> tuple[str, str]:
    """
    Generate a unique filename and its absolute path without touching the filesystem.
    Returns (unique_filename, absolute_file_path).

    Called before the DB INSERT so the Document row can reference the path before
    the file is written — enabling the insert-first, write-after pattern that
    makes deduplication race-safe.
    """
    ct = content_type.lower().split(";")[0].strip()
    save_ext, _ = _MIME_META[ct]
    unique_filename = f"{uuid.uuid4()}.{save_ext}"
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    return unique_filename, os.path.join(settings.UPLOAD_DIR, unique_filename)


def write_upload(content: bytes, file_path: str) -> None:
    """
    Persist bytes to the path returned by prepare_upload_path.
    Only called after the Document INSERT succeeds.
    """
    with open(file_path, "wb") as f:
        f.write(content)
    logger.info(
        "file.saved | path=%s size_bytes=%d",
        os.path.basename(file_path),
        len(content),
    )


def _sanitize_for_log(name: str) -> str:
    """Strip path separators and non-printable characters before logging."""
    basename = os.path.basename(name)
    return _UNSAFE_CHARS_RE.sub("_", basename)[:128]
