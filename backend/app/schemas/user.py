import uuid
from datetime import datetime
from pydantic import BaseModel, field_validator


class UserRegisterRequest(BaseModel):
    email: str
    password: str

    @field_validator("email")
    @classmethod
    def email_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("email must not be empty.")
        return v.lower().strip()

    @field_validator("password")
    @classmethod
    def password_min_length(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("password must be at least 8 characters.")
        return v


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    credits: int
    created_at: datetime
    deleted_at: datetime | None = None

    model_config = {"from_attributes": True}


class CreditUpdateRequest(BaseModel):
    amount: int  # positive to add, negative to subtract


class MeResponse(UserResponse):
    """Extended profile returned by GET /me — adds computed usage stats."""
    documents_processed: int = 0
