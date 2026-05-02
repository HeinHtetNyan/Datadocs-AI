import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Column, DateTime, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = Column(String, unique=True, nullable=False, index=True)
    hashed_password = Column(String, nullable=False)
    role = Column(String, nullable=False, default="USER")   # "USER" | "ADMIN"
    credits = Column(Integer, nullable=False, default=10)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    deleted_at = Column(DateTime, nullable=True)

    __table_args__ = (
        CheckConstraint("credits >= 0", name="ck_users_credits_non_negative"),
        # Speeds up active-user lookups while keeping deleted rows out of the index.
        Index(
            "ix_users_active",
            "id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_users_active_email",
            "email",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Enforce single-admin invariant at the database level (PostgreSQL partial unique index).
        Index(
            "ux_users_single_admin",
            "role",
            unique=True,
            postgresql_where=text("role = 'ADMIN'"),
        ),
    )
