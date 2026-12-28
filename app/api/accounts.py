"""2. 账号管理 API（严格不回显 cookie 值，文件 600 权限）"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.db import get_conn, now_str
from app.logging_util import log_event
from app.sync_engine import check_and_record_account_cookie, save_cookie_file

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


class AccountCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    email: str = Field(default="", max_length=128)


class AccountToggle(BaseModel):
    enabled: bool


def _public_account(row: Any, conv_count: int = 0) -> dict[str, Any]:
    """剥离任何可能敏感的内部路径细节，仅返回安全状态字段"""
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
        "enabled": bool(row["enabled"]),
        "has_cookie": bool(row["cookie_path"] and Path(row["cookie_path"]).exists()),
        "cookie_count": row["cookie_count"],
        "cookie_updated_at": row["cookie_updated_at"] or "",
        "cookie_status": row["cookie_status"] or "missing",
        "cookie_checked_at": row["cookie_checked_at"] or "",
        "cookie_message": row["cookie_message"] or "",
        "last_sync_at": row["last_sync_at"] or "",
        "last_sync_status": row["last_sync_status"] or "",
        "conversation_count": conv_count,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@router.get("")
def list_accounts():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM accounts ORDER BY id ASC").fetchall()
        counts = {
            r["account_id"]: r["cnt"]
            for r in conn.execute(
                "SELECT account_id, COUNT(*) AS cnt FROM conversations GROUP BY account_id"
            ).fetchall()
        }
    return {"accounts": [_public_account(r, counts.get(r["id"], 0)) for r in rows]}


@router.post("")
def create_account(payload: AccountCreate):
    name = payload.name.strip()
    email = payload.email.strip()
    if not name:
        raise HTTPException(status_code=400, detail="账号名称不能为空")

    ts = now_str()
    try:
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO accounts (name, email, enabled, cookie_status, created_at, updated_at)
                VALUES (?, ?, 1, 'missing', ?, ?)
                """,
                (name, email, ts, ts),
            )
            acc_id = cur.lastrowid
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():
            raise HTTPException(status_code=409, detail=f"账号名称 '{name}' 已存在") from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    log_event("INFO", "accounts", f"新增账号: {name} ({email or '无邮箱标识'})")
    return {"account": _public_account(row, 0)}


@router.post("/{account_id}/cookie")
async def upload_cookie(account_id: int, file: UploadFile = File(...)):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")

    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="cookie 文件过大（限制 5MB）")

    try:
        cookie_path, count = save_cookie_file(row["name"], raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ts = now_str()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE accounts
            SET cookie_path = ?, cookie_count = ?, cookie_updated_at = ?,
                cookie_status = 'unchecked', cookie_message = '已上传，待检测', updated_at = ?
            WHERE id = ?
            """,
            (cookie_path, count, ts, ts, account_id),
        )
        updated = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        cnt = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ?", (account_id,)
        ).fetchone()[0]

    log_event("INFO", "accounts", f"账号 {row['name']} 上传/更新 cookie（共 {count} 条，权限已设为 600）")
    return {"ok": True, "cookie_count": count, "account": _public_account(updated, cnt)}


@router.post("/{account_id}/check")
async def check_cookie(account_id: int):
    try:
        result = await check_and_record_account_cookie(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return result


@router.patch("/{account_id}/toggle")
def toggle_account(account_id: int, payload: AccountToggle):
    ts = now_str()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="账号不存在")
        conn.execute(
            "UPDATE accounts SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if payload.enabled else 0, ts, account_id),
        )
        updated = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        cnt = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ?", (account_id,)
        ).fetchone()[0]
    log_event("INFO", "accounts", f"账号 {row['name']} 已{'启用' if payload.enabled else '停用'}")
    return {"account": _public_account(updated, cnt)}


@router.delete("/{account_id}")
def delete_account(account_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="账号不存在")
        cookie_path = row["cookie_path"]
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))

    if cookie_path:
        try:
            Path(cookie_path).unlink(missing_ok=True)
        except OSError:
            pass
    log_event("INFO", "accounts", f"已删除账号 {row['name']} 及其 cookie 文件")
    return {"ok": True}
