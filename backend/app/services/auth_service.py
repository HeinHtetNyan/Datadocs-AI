"""
Authentication helpers: password hashing, JWT encoding/decoding, atomic credit deduction.
"""
import logging
import uuid
from datetime import datetime, timedelta
from typing import Optional

import jwt
from passlib.context import CryptContext
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.credits_ledger import CreditLedger, CreditReason
from app.models.user import User

logger = logging.getLogger(__name__)

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str) -> str:
    return _pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return _pwd_context.verify(plain, hashed)


def create_token(user_id: str, role: str) -> str:
    payload = {
        "sub": user_id,
        "role": role,
        "exp": datetime.utcnow() + timedelta(hours=settings.JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def decode_token(token: str) -> dict:
    """Decode and verify a JWT. Raises jwt.PyJWTError on any failure."""
    return jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])


def create_report_download_token(user_id: str, filename: str, expires_in_seconds: int | None = None) -> str:
    ttl = expires_in_seconds or settings.REPORT_DOWNLOAD_TOKEN_TTL_SECONDS
    payload = {
        "sub": user_id,
        "filename": filename,
        "type": "report_download",
        "exp": datetime.utcnow() + timedelta(seconds=ttl),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def decode_report_download_token(token: str) -> dict:
    payload = decode_token(token)
    if payload.get("type") != "report_download":
        raise jwt.InvalidTokenError("Invalid token type.")
    if not payload.get("sub") or not payload.get("filename"):
        raise jwt.InvalidTokenError("Missing report token claims.")
    return payload


def deduct_credit(
    db: Session,
    user_id: str,
    document_id: Optional[str] = None,
) -> bool:
    """
    Atomically decrement credits by 1 only when credits > 0, and append a ledger row.

    Does NOT commit — the caller owns the transaction so that the credit deduction
    and the document INSERT land in a single atomic commit.

    Returns True if the deduction was applied, False if the user had no credits.
    """
    result = db.execute(
        update(User)
        .where(User.id == user_id, User.credits > 0)
        .values(credits=User.credits - 1)
    )
    if result.rowcount == 0:
        return False

    db.add(CreditLedger(
        user_id=uuid.UUID(user_id),
        delta=-1,
        reason=CreditReason.UPLOAD,
        document_id=uuid.UUID(document_id) if document_id else None,
    ))
    return True


def adjust_credits(db: Session, user: User, amount: int) -> User:
    """
    Add or subtract credits for admin-initiated adjustments.

    Validates that the result is non-negative, writes a ledger entry, and commits.
    Raises ValueError if the adjustment would push credits below zero.
    """
    new_credits = user.credits + amount
    if new_credits < 0:
        raise ValueError(
            f"Cannot reduce credits below 0 (current: {user.credits}, delta: {amount})."
        )
    user.credits = new_credits
    db.add(CreditLedger(
        user_id=user.id,
        delta=amount,
        reason=CreditReason.ADMIN_ADJUST,
    ))
    db.commit()
    db.refresh(user)
    return user
