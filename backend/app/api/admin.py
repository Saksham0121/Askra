"""
Admin API — user management, audit logs (Admin only).
"""
from __future__ import annotations
from datetime import datetime, timezone
from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Query
from app.auth.dependencies import require_admin
from app.auth.models import UserInDB, UserPublic, UserUpdateRequest
from app.database import users_collection, analytics_collection

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _oid(value: str) -> ObjectId:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=400, detail="Invalid user ID format")


@router.get("/users")
async def list_users(current_user: UserInDB = Depends(require_admin)):
    cursor = users_collection().find({}, {"hashed_password": 0}).sort("created_at", -1)
    users = await cursor.to_list(length=500)
    for u in users:
        u["_id"] = str(u["_id"])
    return {"users": users}


@router.patch("/users/{user_id}")
async def update_user(
    user_id: str,
    body: UserUpdateRequest,
    current_user: UserInDB = Depends(require_admin),
):
    updates = body.model_dump(mode="json", exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    if "department" in updates:
        updates["department"] = updates["department"].lower()

    # Prevent an admin from locking themselves out (or leaving no admins).
    if str(current_user.id) == user_id and (
        updates.get("is_active") is False or updates.get("role", "admin") != "admin"
    ):
        raise HTTPException(status_code=400, detail="You cannot demote or deactivate your own account")

    result = await users_collection().update_one(
        {"_id": _oid(user_id)},
        {"$set": updates},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")

    await analytics_collection().insert_one({
        "event": "admin_user_update",
        "actor_id": str(current_user.id),
        "target_user_id": user_id,
        "changes": updates,
        "timestamp": datetime.now(timezone.utc),
    })
    return {"message": "User updated"}


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    current_user: UserInDB = Depends(require_admin),
):
    if str(current_user.id) == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    result = await users_collection().delete_one({"_id": _oid(user_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    await analytics_collection().insert_one({
        "event": "admin_user_delete",
        "actor_id": str(current_user.id),
        "target_user_id": user_id,
        "timestamp": datetime.now(timezone.utc),
    })
    return {"message": "User deleted"}


@router.get("/audit-logs")
async def audit_logs(
    limit: int = Query(100, ge=1, le=500),
    current_user: UserInDB = Depends(require_admin),
):
    cursor = analytics_collection().find({}, {"_id": 0}).sort("timestamp", -1).limit(limit)
    logs = await cursor.to_list(length=limit)
    return {"logs": logs}
