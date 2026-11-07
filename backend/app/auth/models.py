"""
Auth Models — User, Role, Token schemas.
"""
from __future__ import annotations
from datetime import datetime
from enum import Enum
from typing import Optional
from pydantic import BaseModel, EmailStr, Field


class Role(str, Enum):
    ADMIN = "admin"
    HR = "hr"
    MANAGER = "manager"
    EMPLOYEE = "employee"


# ── DB Models ──────────────────────────────────────────────────────────────
class UserInDB(BaseModel):
    id: Optional[str] = Field(default=None, alias="_id")
    email: EmailStr
    full_name: str
    hashed_password: str
    role: str = Role.EMPLOYEE
    department: str = "general"
    is_active: bool = True
    created_at: datetime = Field(default_factory=datetime.utcnow)
    last_login: Optional[datetime] = None

    model_config = {"populate_by_name": True}


class UserPublic(BaseModel):
    id: Optional[str] = Field(default=None, alias="_id")
    email: str
    full_name: str
    role: str
    department: str
    is_active: bool
    created_at: datetime

    model_config = {"populate_by_name": True}


# ── Request / Response Schemas ─────────────────────────────────────────────
class RegisterRequest(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=72)
    # Accepted for backwards compatibility with older clients but IGNORED:
    # self-service sign-up always yields a general-department employee.
    department: str = Field(default="general", max_length=50)
    role: str = Field(default=Role.EMPLOYEE.value, max_length=20)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class RefreshRequest(BaseModel):
    refresh_token: str


class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: UserPublic


class TokenData(BaseModel):
    user_id: str
    email: str
    role: str
    token_type: str = "access"


class UserUpdateRequest(BaseModel):
    full_name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    role: Optional[Role] = None
    department: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,50}$")
    is_active: Optional[bool] = None
