"""
Authentication routes: register, login, and current-user profile.
"""
import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.document import Document
from app.models.user import User
from app.schemas.user import MeResponse, TokenResponse, UserRegisterRequest, UserResponse
from app.services.auth_service import create_token, hash_password, verify_password
from app.services.user_metrics import increment_users_deleted_count

logger = logging.getLogger(__name__)

router = APIRouter()
me_router = APIRouter()


@router.post("/register", response_model=UserResponse, status_code=201)
def register(body: UserRegisterRequest, db: Session = Depends(get_db)) -> User:
    has_admin = (
        db.query(User.id)
        .filter(User.role == "ADMIN", User.deleted_at.is_(None))
        .first() is not None
    )
    assigned_role = "USER" if has_admin else "ADMIN"

    user = User(
        email=body.email,
        hashed_password=hash_password(body.password),
        role=assigned_role,
    )
    try:
        db.add(user)
        db.commit()
        db.refresh(user)
    except IntegrityError:
        db.rollback()
        # If email is already taken, keep current behavior.
        existing = db.query(User.id).filter(User.email == body.email).first()
        if existing:
            raise HTTPException(status_code=409, detail="Email already registered.")

        # Concurrency case: two "first users" raced for ADMIN.
        # DB-level single-admin index rejects one; fallback user becomes USER.
        if assigned_role == "ADMIN":
            user = User(
                email=body.email,
                hashed_password=hash_password(body.password),
                role="USER",
            )
            try:
                db.add(user)
                db.commit()
                db.refresh(user)
            except IntegrityError:
                db.rollback()
                raise HTTPException(status_code=409, detail="Email already registered.")
        else:
            raise HTTPException(status_code=409, detail="Registration failed.")

    if user.role == "ADMIN":
        logger.info("auth.register.admin_created | user_id=%s email=%s", user.id, user.email)
    else:
        logger.info("auth.register.user_created | user_id=%s email=%s", user.id, user.email)
    return user


@router.post("/login", response_model=TokenResponse)
def login(
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
) -> dict:
    user = (
        db.query(User)
        .filter(
            User.email == form.username.lower().strip(),
            User.deleted_at.is_(None),
        )
        .first()
    )
    if not user or not verify_password(form.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid credentials.")

    token = create_token(str(user.id), user.role)
    logger.info("auth.login | user_id=%s", user.id)
    return {"access_token": token, "token_type": "bearer"}


@me_router.delete("/users/{user_id}", status_code=204)
def delete_user(
    user_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    target = db.query(User).filter(User.id == user_id, User.deleted_at.is_(None)).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    # Critical protection: admin account cannot be deleted.
    if target.role == "ADMIN":
        raise HTTPException(status_code=403, detail="Admin cannot be deleted.")
    if current_user.role == "ADMIN" and str(current_user.id) == user_id:
        raise HTTPException(status_code=403, detail="Admin cannot be deleted.")

    # USER can delete only their own account.
    if current_user.role != "ADMIN" and str(current_user.id) != user_id:
        raise HTTPException(status_code=403, detail="Access denied.")

    target.deleted_at = datetime.utcnow()
    db.add(target)
    db.commit()
    increment_users_deleted_count()

    logger.info(
        "user.soft_deleted | user_id=%s deleted_by_user_id=%s deleted_at=%s reason=%s",
        target.id,
        current_user.id,
        target.deleted_at.isoformat(),
        "soft_delete",
    )
    return None


@me_router.get("/me", response_model=MeResponse)
def get_me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    processed = db.query(func.count(Document.id)).filter(
        Document.user_id == current_user.id,
        Document.status.in_(["DONE", "VERIFIED"]),
    ).scalar() or 0

    return {
        "id": current_user.id,
        "email": current_user.email,
        "role": current_user.role,
        "credits": current_user.credits,
        "created_at": current_user.created_at,
        "documents_processed": processed,
    }
