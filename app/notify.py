"""Telegram 通知推送模块（配置存储在 ~/.config/notify/）"""
from __future__ import annotations

import os
from typing import Any

import httpx

from app.config import NOTIFY_DIR, TELEGRAM_CHAT_ID_FILE, TELEGRAM_TOKEN_FILE
from app.db import get_all_settings
from app.logging_util import log_event


def _chmod_600(path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_telegram_credentials() -> tuple[str, str]:
    token = ""
    chat_id = ""
    if TELEGRAM_TOKEN_FILE.exists():
        token = TELEGRAM_TOKEN_FILE.read_text(encoding="utf-8").strip()
    if TELEGRAM_CHAT_ID_FILE.exists():
        chat_id = TELEGRAM_CHAT_ID_FILE.read_text(encoding="utf-8").strip()
    return token, chat_id


def save_telegram_credentials(token: str | None, chat_id: str | None) -> None:
    NOTIFY_DIR.mkdir(parents=True, exist_ok=True)
    if token is not None and token.strip() != "":
        TELEGRAM_TOKEN_FILE.write_text(token.strip() + "\n", encoding="utf-8")
        _chmod_600(TELEGRAM_TOKEN_FILE)
    if chat_id is not None:
        TELEGRAM_CHAT_ID_FILE.write_text(chat_id.strip() + "\n", encoding="utf-8")
        _chmod_600(TELEGRAM_CHAT_ID_FILE)


def mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 8:
        return "***"
    return f"{token[:4]}***{token[-4:]}"


def get_notify_config_public() -> dict[str, Any]:
    token, chat_id = load_telegram_credentials()
    settings = get_all_settings()
    return {
        "has_token": bool(token),
        "token_masked": mask_token(token),
        "chat_id": chat_id,
        "token_file": str(TELEGRAM_TOKEN_FILE),
        "chat_id_file": str(TELEGRAM_CHAT_ID_FILE),
        "notify_on_summary": settings.get("notify_on_summary", "true") == "true",
        "notify_on_cookie_invalid": settings.get("notify_on_cookie_invalid", "true") == "true",
        "notify_on_failure": settings.get("notify_on_failure", "true") == "true",
    }


async def send_telegram_message(text: str, force: bool = False, event_type: str = "summary") -> dict[str, Any]:
    """发送 Telegram 消息；event_type 可为 summary / cookie_invalid / failure / test"""
    settings = get_all_settings()
    if not force:
        flag_map = {
            "summary": "notify_on_summary",
            "cookie_invalid": "notify_on_cookie_invalid",
            "failure": "notify_on_failure",
        }
        key = flag_map.get(event_type)
        if key and settings.get(key, "true") != "true":
            return {"ok": False, "skipped": True, "reason": f"通知开关 {key} 已关闭"}

    token, chat_id = load_telegram_credentials()
    if not token or not chat_id:
        return {"ok": False, "skipped": False, "error": "未配置 Telegram token 或 chat_id"}

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                log_event("INFO", "notify", f"Telegram 推送成功 ({event_type})", event_code="notify_sent", event_params={"event_type": event_type})
                return {"ok": True}
            err = f"HTTP {resp.status_code}: {resp.text[:200]}"
            log_event("ERROR", "notify", f"Telegram 推送失败 ({event_type}): {err}", event_code="notify_failed", event_params={"event_type": event_type, "error": err})
            return {"ok": False, "error": err}
    except Exception as exc:
        err = str(exc)
        log_event("ERROR", "notify", f"Telegram 推送异常 ({event_type}): {err}", event_code="notify_error", event_params={"event_type": event_type, "error": err})
        return {"ok": False, "error": err}
