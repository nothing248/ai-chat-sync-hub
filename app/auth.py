"""本地单用户密码认证模块（基于标准库 scrypt + SQLite 会话哈希）"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

from app.db import get_conn, get_setting, set_settings

SESSION_COOKIE_NAME = "gsd_session"
SESSION_TTL_DAYS = 30
PASSWORD_KEY = "auth_password_hash"
MIN_PASSWORD_LEN = 6


def is_auth_enabled() -> bool:
    return os.environ.get("GSD_AUTH_DISABLED", "false").lower() not in ("1", "true", "yes")


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def is_password_configured() -> bool:
    return bool(get_setting(PASSWORD_KEY, "").strip())


def set_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"密码长度不能少于 {MIN_PASSWORD_LEN} 位")
    set_settings({PASSWORD_KEY: _hash_password(password)})


def verify_password(password: str) -> bool:
    stored = get_setting(PASSWORD_KEY, "").strip()
    if not stored or not password:
        return False
    parts = stored.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = parts[2]
    except ValueError:
        return False
    actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32).hex()
    return hmac.compare_digest(actual, expected)


def create_session() -> tuple[str, int]:
    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=SESSION_TTL_DAYS)
    max_age = SESSION_TTL_DAYS * 24 * 3600
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM auth_sessions WHERE expires_at <= ?",
            (now.strftime("%Y-%m-%d %H:%M:%S"),),
        )
        conn.execute(
            "INSERT INTO auth_sessions (token_hash, created_at, expires_at) VALUES (?, ?, ?)",
            (
                _hash_token(raw_token),
                now.strftime("%Y-%m-%d %H:%M:%S"),
                expires.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
    return raw_token, max_age


def verify_session(raw_token: str | None) -> bool:
    if not raw_token:
        return False
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    token_hash = _hash_token(raw_token)
    with get_conn() as conn:
        row = conn.execute(
            "SELECT token_hash FROM auth_sessions WHERE token_hash = ? AND expires_at > ?",
            (token_hash, now_iso),
        ).fetchone()
    return row is not None


def delete_session(raw_token: str | None) -> None:
    if not raw_token:
        return
    with get_conn() as conn:
        conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (_hash_token(raw_token),))


def clear_all_sessions(keep_token: str | None = None) -> None:
    with get_conn() as conn:
        if keep_token:
            conn.execute(
                "DELETE FROM auth_sessions WHERE token_hash != ?",
                (_hash_token(keep_token),),
            )
        else:
            conn.execute("DELETE FROM auth_sessions")
