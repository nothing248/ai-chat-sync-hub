"""本地单用户认证 API"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.auth import (
    MIN_PASSWORD_LEN,
    SESSION_COOKIE_NAME,
    clear_all_sessions,
    create_session,
    delete_session,
    is_auth_enabled,
    is_password_configured,
    set_password,
    verify_password,
    verify_session,
)
from app.logging_util import log_event

router = APIRouter(prefix="/api/auth", tags=["auth"])


class PasswordPayload(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class ChangePasswordPayload(BaseModel):
    old_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=1, max_length=256)


def _set_session_cookie(response: Response, raw_token: str, max_age: int) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        path="/",
    )


@router.get("/status")
def auth_status(request: Request):
    enabled = is_auth_enabled()
    configured = is_password_configured()
    if not enabled:
        return {
            "auth_enabled": False,
            "configured": configured,
            "authenticated": True,
            "min_password_len": MIN_PASSWORD_LEN,
        }
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return {
        "auth_enabled": True,
        "configured": configured,
        "authenticated": bool(configured and verify_session(token)),
        "min_password_len": MIN_PASSWORD_LEN,
    }


@router.post("/setup")
def auth_setup(payload: PasswordPayload, response: Response):
    if is_password_configured():
        raise HTTPException(status_code=409, detail="管理员密码已设置，请直接登录")
    try:
        set_password(payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    raw_token, max_age = create_session()
    _set_session_cookie(response, raw_token, max_age)
    log_event("INFO", "auth", "已完成首次管理员密码设置并登录", event_code="auth_setup_done")
    return {"ok": True, "authenticated": True}


@router.post("/login")
def auth_login(payload: PasswordPayload, response: Response):
    if not is_password_configured():
        raise HTTPException(status_code=400, detail="尚未设置密码，请先完成首次设置")
    if not verify_password(payload.password):
        log_event("WARNING", "auth", "登录失败：密码错误", event_code="auth_login_failed")
        raise HTTPException(status_code=401, detail="密码错误")

    raw_token, max_age = create_session()
    _set_session_cookie(response, raw_token, max_age)
    log_event("INFO", "auth", "管理员已登录", event_code="auth_login_ok")
    return {"ok": True, "authenticated": True}


@router.post("/logout")
def auth_logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    delete_session(token)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@router.post("/change-password")
def auth_change_password(payload: ChangePasswordPayload, request: Request):
    if not verify_password(payload.old_password):
        raise HTTPException(status_code=401, detail="原密码错误")
    try:
        set_password(payload.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    keep_token = request.cookies.get(SESSION_COOKIE_NAME)
    clear_all_sessions(keep_token=keep_token)
    log_event("INFO", "auth", "管理员已修改密码并注销其他会话", event_code="auth_password_changed")
    return {"ok": True}
