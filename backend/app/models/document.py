import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.database import Base


class Document(Base):
    __tablename__ = "documents"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    filename = Column(String, nullable=False)
    file_path = Column(String, nullable=False)
    status = Column(String, nullable=False, default="PROCESSING")
    # JSONB: binary-format storage, faster reads and index support vs plain JSON.
    result_json = Column(JSONB, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    # Retry tracking
    retry_count = Column(Integer, nullable=False, default=0)

    # Processing timestamps for latency visibility
    processing_started_at = Column(DateTime, nullable=True)
    processing_completed_at = Column(DateTime, nullable=True)

    # Human-in-the-loop correction.
    # original_result_json is set once on the first PATCH and never overwritten.
    original_result_json = Column(JSONB, nullable=True)
    changes_json = Column(JSONB, nullable=True)
    field_metadata_json = Column(JSONB, nullable=True)
    updated_at = Column(DateTime, nullable=True)

    # Optimistic concurrency — incremented atomically on every successful PATCH.
    version = Column(Integer, nullable=False, default=0)

    # Upload provenance — SHA-256 of the raw file bytes for duplicate detection.
    source_file_hash = Column(String(64), nullable=True)

    # Soft-delete support (future use — not enforced by any endpoint yet).
    deleted_at = Column(DateTime, nullable=True)

    # Last human editor identifier (future use — for multi-user attribution).
    last_editor = Column(String, nullable=True)

    # Owning user — nullable so existing documents without auth remain valid.
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        # Queries filter by status in every hot path (worker, metrics, PATCH guard).
        Index("ix_documents_status", "status"),
        # Range scans and ordering for list/dashboard queries.
        Index("ix_documents_created_at", "created_at"),
        Index("ix_documents_processing_completed_at", "processing_completed_at"),
        # Used by the OCC read in the PATCH route.
        Index("ix_documents_version", "version"),
        # GIN index enables fast containment queries (@>, ?, ?|) on result_json.
        # Future scaling note: if the GIN index grows too large or write amplification
        # becomes a bottleneck, replace with targeted expression indexes, e.g.:
        #   CREATE INDEX ix_documents_result_total ON documents ((result_json->>'total'));
        # Or use a partial GIN covering only DONE rows:
        #   CREATE INDEX ... ON documents USING gin(result_json) WHERE status = 'DONE';
        # Do not change this index until query patterns justify the trade-off.
        Index(
            "ix_documents_result_json_gin",
            "result_json",
            postgresql_using="gin",
        ),
        # Unique partial index — enforces one document per file hash at the DB level.
        # Partial (WHERE NOT NULL) so legacy rows without a hash are excluded.
        Index(
            "ix_documents_source_file_hash",
            "source_file_hash",
            unique=True,
            postgresql_where="source_file_hash IS NOT NULL",
        ),
        # Covering index for ownership + status queries (e.g. /me usage count).
        # Including 'id' lets PostgreSQL satisfy COUNT(id) with an index-only scan
        # once the visibility map is warm, avoiding a heap fetch entirely.
        Index("ix_documents_user_id_status_id", "user_id", "status", "id"),
    )
