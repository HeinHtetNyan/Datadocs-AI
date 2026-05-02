import enum
import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, Enum as SAEnum, ForeignKey, Index, Integer
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class CreditReason(str, enum.Enum):
    UPLOAD = "upload"
    ADMIN_ADJUST = "admin_adjust"


class CreditLedger(Base):
    __tablename__ = "credits_ledger"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    delta = Column(Integer, nullable=False)
    # Mapped to the PostgreSQL ENUM type created by the migration.
    # create_type=False: SQLAlchemy must not emit CREATE TYPE — the migration owns the type lifecycle.
    # values_callable: by default SQLAlchemy sends the enum member NAME (e.g. "UPLOAD");
    # we override it to send the member VALUE (e.g. "upload") to match the PG ENUM labels.
    reason = Column(
        SAEnum(
            CreditReason,
            name="credit_reason",
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        # Constraint is now enforced by the PostgreSQL ENUM type itself; no CHECK needed.
        Index("ix_credits_ledger_user_id", "user_id"),
        Index("ix_credits_ledger_created_at", "created_at"),
    )
