import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel


class DocumentUploadResponse(BaseModel):
    id: uuid.UUID
    filename: str
    status: str
    version: int = 0
    source_file_hash: Optional[str] = None
    created_at: datetime
    user_id: Optional[uuid.UUID] = None
    # True when the upload matched an existing document and no new task was enqueued.
    duplicate: bool = False

    model_config = {"from_attributes": True}


class DocumentResponse(BaseModel):
    id: uuid.UUID
    status: str
    result_json: Optional[Any] = None
    original_result_json: Optional[Any] = None
    changes_json: Optional[Any] = None
    field_metadata_json: Optional[Any] = None
    version: int = 0
    source_file_hash: Optional[str] = None
    retry_count: int = 0
    processing_started_at: Optional[datetime] = None
    processing_completed_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    user_id: Optional[uuid.UUID] = None

    model_config = {"from_attributes": True}


class DocumentPatchRequest(BaseModel):
    """
    Partial update to result_json fields.
    Only the keys provided are merged into the existing result — omitted keys are kept.

    Example:
        {"merchant": "Corrected Name", "total": 25.50}
    """
    result_json: dict[str, Any]
