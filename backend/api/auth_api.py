"""
Authentication & User Management API endpoints (/api/auth).
"""

from __future__ import annotations

import logging
import re
import time
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from api.logs import add_log
from core.auth_service import (
    authenticate_user,
    change_own_password,
    check_user_default_password,
    create_user,
    delete_user,
    list_users,
    revoke_token,
    update_user,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

_LOGIN_WINDOW_SEC = 60.0
_MAX_FAILS_PER_USER_IP = 6
_MAX_FAILS_PER_IP = 15
_failed_attempts: Dict[str, List[float]] = {}


def _prune_attempts(key: str, now: float) -> List[float]:
    cutoff = now - _LOGIN_WINDOW_SEC
    recent = [ts for ts in _failed_attempts.get(key, []) if ts > cutoff]
    if recent:
        _failed_attempts[key] = recent
    else:
        _failed_attempts.pop(key, None)
    return recent


def _record_failed_attempt(u_key: str, ip_key: str, now: float) -> None:
    if len(_failed_attempts) > 5000:
        _failed_attempts.clear()
    for key in (u_key, ip_key):
        recent = _prune_attempts(key, now)
        recent.append(now)
        _failed_attempts[key] = recent


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)
    remember: bool = True


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=4, max_length=128)


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=4, max_length=128)
    full_name: str = Field(default="", max_length=100)
    role: Literal["admin", "viewer"] = "viewer"
    enabled: bool = True


class UserUpdateRequest(BaseModel):
    full_name: Optional[str] = Field(default=None, max_length=100)
    role: Optional[Literal["admin", "viewer"]] = None
    enabled: Optional[bool] = None
    new_password: Optional[str] = Field(default=None, max_length=128)


def _require_admin(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Vui lòng đăng nhập để tiếp tục.")
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ tài khoản Admin mới được phép thực hiện thao tác này.")
    return user


@router.post("/login")
@router.post("/login/")
async def login_endpoint(payload: LoginRequest, request: Request, response: Response):
    """Authenticate username + password and issue a Bearer session token."""
    client_ip = request.client.host if request.client else "unknown"
    uname = re.sub(r"\s+", "", (payload.username or "").strip()).lower()
    u_key = f"u:{client_ip}:{uname}"
    ip_key = f"ip:{client_ip}"
    now = time.time()

    u_recent = _prune_attempts(u_key, now)
    ip_recent = _prune_attempts(ip_key, now)
    if len(u_recent) >= _MAX_FAILS_PER_USER_IP or len(ip_recent) >= _MAX_FAILS_PER_IP:
        oldest = min(u_recent[0] if u_recent else now, ip_recent[0] if ip_recent else now)
        wait_sec = max(1, int(_LOGIN_WINDOW_SEC - (now - oldest)))
        raise HTTPException(
            status_code=429,
            detail=f"Quá nhiều lần đăng nhập sai liên tiếp. Vui lòng thử lại sau {wait_sec} giây.",
        )

    res = await authenticate_user(payload.username, payload.password, remember=payload.remember)
    if not res:
        _record_failed_attempt(u_key, ip_key, time.time())
        await add_log("WARNING", "auth", f"Đăng nhập thất bại cho tài khoản '{payload.username.strip()}'")
        raise HTTPException(status_code=401, detail="Tên đăng nhập hoặc mật khẩu không đúng (hoặc tài khoản đã bị khóa).")

    _failed_attempts.pop(u_key, None)
    token, expires_in, user = res
    response.set_cookie(
        key="gw_token",
        value=token,
        max_age=expires_in,
        httponly=True,
        samesite="strict",
        path="/api",
    )
    await add_log("INFO", "auth", f"Người dùng '{user['username']}' ({user['role']}) đã đăng nhập")
    return {
        "token": token,
        "expires_in": expires_in,
        "user": user,
    }


@router.post("/logout")
@router.post("/logout/")
async def logout_endpoint(request: Request, response: Response):
    """Revoke current session token."""
    token = getattr(request.state, "token", None)
    user = getattr(request.state, "user", None)
    await revoke_token(token)
    response.delete_cookie(key="gw_token", path="/api")
    if user:
        await add_log("INFO", "auth", f"Người dùng '{user['username']}' đã đăng xuất")
    return {"message": "Đã đăng xuất an toàn"}


@router.get("/me")
@router.get("/me/")
async def get_current_user(request: Request):
    """Return authenticated user profile for current Bearer token."""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Phiên đăng nhập không hợp lệ hoặc đã hết hạn.")
    return {
        **user,
        "using_default_password": await check_user_default_password(user["id"]),
    }


@router.post("/change-password")
@router.post("/change-password/")
async def change_password_endpoint(payload: ChangePasswordRequest, request: Request):
    """Allow logged-in user (Admin or Viewer) to change their own password."""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Vui lòng đăng nhập để tiếp tục.")
    token = getattr(request.state, "token", None)
    try:
        await change_own_password(
            user_id=user["id"],
            current_password=payload.current_password,
            new_password=payload.new_password,
            current_token=token,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await add_log("INFO", "auth", f"Tài khoản '{user['username']}' đã đổi mật khẩu")
    return {"message": "Đã đổi mật khẩu thành công"}


@router.get("/users")
@router.get("/users/")
async def list_users_endpoint(request: Request):
    """List all users (Admin only)."""
    _require_admin(request)
    return await list_users()


@router.post("/users", status_code=201)
@router.post("/users/", status_code=201)
async def create_user_endpoint(payload: UserCreateRequest, request: Request):
    """Create a new Admin or Viewer account (Admin only)."""
    actor = _require_admin(request)
    try:
        user = await create_user(
            username=payload.username,
            password=payload.password,
            full_name=payload.full_name,
            role=payload.role,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await add_log("INFO", "auth", f"Admin '{actor['username']}' đã tạo tài khoản '{user['username']}' ({user['role']})")
    return user


@router.put("/users/{user_id}")
async def update_user_endpoint(user_id: int, payload: UserUpdateRequest, request: Request):
    """Update user profile, role, active state, or reset password (Admin only)."""
    actor = _require_admin(request)
    try:
        updated = await update_user(
            user_id=user_id,
            actor_user_id=actor["id"],
            full_name=payload.full_name,
            role=payload.role,
            enabled=payload.enabled,
            new_password=payload.new_password,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await add_log("INFO", "auth", f"Admin '{actor['username']}' đã cập nhật tài khoản '{updated['username']}' ({updated['role']})")
    return updated


@router.delete("/users/{user_id}")
async def delete_user_endpoint(user_id: int, request: Request):
    """Delete a user account (Admin only)."""
    actor = _require_admin(request)
    try:
        deleted_name = await delete_user(user_id=user_id, actor_user_id=actor["id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await add_log("INFO", "auth", f"Admin '{actor['username']}' đã xóa tài khoản '{deleted_name}'")
    return {"message": f"Đã xóa tài khoản '{deleted_name}'"}
