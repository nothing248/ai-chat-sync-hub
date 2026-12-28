"""6. 推送设置 API"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import set_settings
from app.logging_util import log_event
from app.notify import (
    get_notify_config_public,
    save_telegram_credentials,
    send_telegram_message,
)

router = APIRouter(prefix="/api/notify", tags=["notify"])


class NotifyConfigUpdate(BaseModel):
    token: str | None = None
    chat_id: str | None = None
    notify_on_summary: bool = True
    notify_on_cookie_invalid: bool = True
    notify_on_failure: bool = True


@router.get("")
def get_notify():
    return get_notify_config_public()


@router.put("")
def update_notify(payload: NotifyConfigUpdate):
    try:
        save_telegram_credentials(payload.token, payload.chat_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"保存通知配置失败: {exc}") from exc

    set_settings(
        {
            "notify_on_summary": "true" if payload.notify_on_summary else "false",
            "notify_on_cookie_invalid": "true" if payload.notify_on_cookie_invalid else "false",
            "notify_on_failure": "true" if payload.notify_on_failure else "false",
        }
    )
    log_event("INFO", "notify", "已更新 Telegram 推送配置及通知开关", event_code="notify_config_updated")
    return {"ok": True, **get_notify_config_public()}


@router.post("/test")
async def test_notify():
    res = await send_telegram_message(
        "[Gemini同步看板] 这是一条测试推送消息 ✅",
        force=True,
        event_type="test",
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or res.get("reason") or "发送失败")
    return {"ok": True, "message": "测试推送已发送"}
