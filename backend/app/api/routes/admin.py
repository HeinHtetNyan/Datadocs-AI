"""
Admin-only routes for user management.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import require_admin
from app.core.database import get_db
from app.models.user import User
from app.schemas.user import CreditUpdateRequest, UserResponse
from app.services.auth_service import adjust_credits

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/users/{user_id}/credits", response_model=UserResponse)
def update_credits(
    user_id: str,
    body: CreditUpdateRequest,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
) -> User:
    user = db.query(User).filter(User.id == user_id, User.deleted_at.is_(None)).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    try:
        user = adjust_credits(db, user, body.amount)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    logger.info(
        "admin.credits_updated | user_id=%s delta=%d new_credits=%d",
        user_id, body.amount, user.credits,
    )
    return user


@router.get("/users/{user_id}", response_model=UserResponse)
def get_user(
    user_id: str,
    include_deleted: bool = Query(default=False),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
) -> User:
    query = db.query(User).filter(User.id == user_id)
    if not include_deleted:
        query = query.filter(User.deleted_at.is_(None))
    user = query.first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    return user
