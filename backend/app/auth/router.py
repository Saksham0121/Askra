"""
Auth Router — /auth endpoints.
"""
from __future__ import annotations
from datetime import datetime, timezone
from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request, status, Depends
from pymongo.errors import DuplicateKeyError
from jose import JWTError
from app.auth.models import (
    LoginRequest, RefreshRequest, RegisterRequest, Token, UserPublic, UserUpdateRequest
)
from app.auth.service import (
    hash_password, verify_password,
    create_access_token, create_refresh_token, decode_token,
)
from app.auth.dependencies import get_current_user
from app.config import get_settings
from app.database import users_collection
from app.ratelimit import RateLimiter, client_ip
from app.auth.models import UserInDB, Role

router = APIRouter(prefix="/auth", tags=["auth"])

_login_limiter = RateLimiter(max_calls=10, per_seconds=300)     # per IP+email
_login_ip_limiter = RateLimiter(max_calls=50, per_seconds=300)  # per IP (credential stuffing)
_register_limiter = RateLimiter(max_calls=5, per_seconds=3600)  # per IP
_refresh_limiter = RateLimiter(max_calls=30, per_seconds=300)   # per IP


def _to_public(doc: dict) -> UserPublic:
    doc["_id"] = str(doc["_id"])
    return UserPublic(**doc)


@router.post("/register", response_model=UserPublic, status_code=201)
async def register(body: RegisterRequest, request: Request):
    _register_limiter.check(client_ip(request))
    if len(body.password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Password cannot exceed 72 bytes.")

    email = body.email.lower()
    col = users_collection()
    if await col.find_one({"email": email}):
        raise HTTPException(status_code=409, detail="Email already registered")

    # Privilege is never self-assigned. Sign-up yields a general employee;
    # admins promote users via PATCH /api/admin/users/{id}. Operators can
    # pre-authorise bootstrap admins with BOOTSTRAP_ADMIN_EMAILS.
    if email in get_settings().bootstrap_admin_list:
        user_role, department = Role.ADMIN.value, "general"
    else:
        user_role, department = Role.EMPLOYEE.value, "general"

    doc = {
        "email": email,
        "full_name": body.full_name.strip(),
        "hashed_password": hash_password(body.password),
        "role": user_role,
        "department": department,
        "is_active": True,
        "created_at": datetime.now(timezone.utc),
        "last_login": None,
    }
    try:
        result = await col.insert_one(doc)
    except DuplicateKeyError:  # race between find_one and insert (unique index)
        raise HTTPException(status_code=409, detail="Email already registered")
    doc["_id"] = str(result.inserted_id)
    return UserPublic(**doc)


@router.post("/login", response_model=Token)
async def login(body: LoginRequest, request: Request):
    ip = client_ip(request)
    email = body.email.lower()
    _login_ip_limiter.check(ip)
    _login_limiter.check(f"{ip}:{email}")

    col = users_collection()
    user_doc = await col.find_one({"email": email}) or await col.find_one({"email": body.email})
    if not user_doc or not verify_password(body.password, user_doc["hashed_password"]):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if not user_doc.get("is_active", True):
        raise HTTPException(status_code=403, detail="Account deactivated. Please contact support.")

    user_id = str(user_doc["_id"])
    token_payload = {"sub": user_id, "email": user_doc["email"], "role": user_doc["role"]}

    await col.update_one(
        {"_id": user_doc["_id"]},
        {"$set": {"last_login": datetime.now(timezone.utc)}},
    )

    user_doc["_id"] = user_id
    return Token(
        access_token=create_access_token(token_payload),
        refresh_token=create_refresh_token(token_payload),
        user=UserPublic(**user_doc),
    )


@router.post("/refresh", response_model=Token)
async def refresh(body: RefreshRequest, request: Request):
    _refresh_limiter.check(client_ip(request))
    refresh_token = body.refresh_token
    if not refresh_token:
        raise HTTPException(status_code=400, detail="Refresh token is required")

    try:
        token_data = decode_token(refresh_token, expected_type="refresh")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    col = users_collection()
    user_doc = None
    try:
        user_doc = await col.find_one({"_id": ObjectId(token_data.user_id)})
    except Exception:
        pass

    if not user_doc:
        user_doc = await col.find_one({"_id": token_data.user_id})

    if not user_doc:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    if not user_doc.get("is_active", True):
        raise HTTPException(status_code=403, detail="Account deactivated")

    user_id = str(user_doc["_id"])
    token_payload = {"sub": user_id, "email": user_doc["email"], "role": user_doc["role"]}
    user_doc["_id"] = user_id
    return Token(
        access_token=create_access_token(token_payload),
        refresh_token=create_refresh_token(token_payload),
        user=UserPublic(**user_doc),
    )


@router.get("/me", response_model=UserPublic)
async def me(current_user: UserInDB = Depends(get_current_user)):
    return current_user
