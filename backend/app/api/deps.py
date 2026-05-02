"""
Reusable FastAPI dependencies for authentication and authorization.
"""
import jwt
from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.user import User
from app.services.auth_service import decode_token

# tokenUrl tells Swagger UI where to POST credentials to get a token.
_oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")
_optional_oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


def get_current_user(
    token: str = Depends(_oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Extract and validate the Bearer JWT; return the authenticated User."""
    try:
        payload = decode_token(token)
        user_id: str | None = payload.get("sub")
        if not user_id:
            raise ValueError("missing sub claim")
    except (jwt.PyJWTError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid or expired token.")

    user = db.query(User).filter(User.id == user_id, User.deleted_at.is_(None)).first()
    if not user:
        deleted_user = db.query(User.id).filter(User.id == user_id, User.deleted_at.isnot(None)).first()
        if deleted_user:
            raise HTTPException(status_code=401, detail="User not found.")
        raise HTTPException(status_code=401, detail="User not found.")
    return user


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    """Allow only ADMIN users; raises 403 otherwise."""
    if current_user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Admin access required.")
    return current_user


def get_optional_current_user(
    token: str | None = Depends(_optional_oauth2_scheme),
    db: Session = Depends(get_db),
) -> User | None:
    """Return the authenticated User when Bearer token is present, else None."""
    if not token:
        return None

    try:
        payload = decode_token(token)
        user_id: str | None = payload.get("sub")
        if not user_id:
            raise ValueError("missing sub claim")
    except (jwt.PyJWTError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid or expired token.")

    user = db.query(User).filter(User.id == user_id, User.deleted_at.is_(None)).first()
    if not user:
        deleted_user = db.query(User.id).filter(User.id == user_id, User.deleted_at.isnot(None)).first()
        if deleted_user:
            raise HTTPException(status_code=401, detail="User not found.")
        raise HTTPException(status_code=401, detail="User not found.")
    return user
