"""2. 账号管理 API（严格不回显 cookie 值，文件 600 权限）"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.db import get_conn, now_str
from app.logging_util import log_event
from app.platforms import is_cli_platform, is_valid_platform, normalize_platform
from app.sync_engine import check_and_record_account_cookie, save_cookie_file

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


class AccountCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    email: str = Field(default="", max_length=128)
    platform: str = Field(default="gemini", max_length=32)
    reuse_cookie_from_id: int | None = None
    source_mode: str = Field(default="local", max_length=16)
    remote_host_id: int | None = None
    ssh_host: str = Field(default="", max_length=255)
    ssh_port: int = Field(default=22, ge=1, le=65535)
    ssh_user: str = Field(default="", max_length=64)
    ssh_key_path: str = Field(default="", max_length=512)


class AccountToggle(BaseModel):
    enabled: bool


def _public_account(row: Any, conv_count: int = 0, host_map: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    """剥离任何可能敏感的内部路径细节，仅返回安全状态字段"""
    keys = row.keys()
    source_mode = row["source_mode"] if "source_mode" in keys and row["source_mode"] else "local"
    remote_host_id = row["remote_host_id"] if "remote_host_id" in keys else None
    remote_host = host_map.get(remote_host_id) if (host_map and remote_host_id is not None) else None
    return {
        "id": row["id"],
        "platform": row["platform"] if "platform" in keys and row["platform"] else "gemini",
        "name": row["name"],
        "email": row["email"],
        "enabled": bool(row["enabled"]),
        "source_mode": source_mode,
        "remote_host_id": remote_host_id,
        "remote_host": remote_host,
        "shared_cookie_account_id": row["shared_cookie_account_id"] if "shared_cookie_account_id" in keys else None,
        "has_cookie": bool(row["cookie_path"] and Path(row["cookie_path"]).exists()),
        "cookie_count": row["cookie_count"],
        "cookie_updated_at": row["cookie_updated_at"] or "",
        "cookie_status": row["cookie_status"] or "missing",
        "cookie_checked_at": row["cookie_checked_at"] or "",
        "cookie_message": row["cookie_message"] or "",
        "last_sync_at": row["last_sync_at"] or "",
        "last_sync_status": row["last_sync_status"] or "",
        "schedule_enabled": (None if row["schedule_enabled"] is None else bool(row["schedule_enabled"])) if "schedule_enabled" in keys else None,
        "schedule_time": (row["schedule_time"] or "") if "schedule_time" in keys else "",
        "last_scheduled_date": (row["last_scheduled_date"] or "") if "last_scheduled_date" in keys else "",
        "conversation_count": conv_count,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _load_host_map(conn: Any) -> dict[int, dict[str, Any]]:
    rows = conn.execute("SELECT id, name, host, port, username, key_path FROM cli_remote_hosts").fetchall()
    return {
        int(r["id"]): {
            "id": int(r["id"]),
            "name": r["name"],
            "host": r["host"],
            "port": int(r["port"]),
            "username": r["username"],
            "has_key": bool((r["key_path"] or "").strip()),
        }
        for r in rows
    }


@router.get("")
def list_accounts(platform: str | None = None):
    with get_conn() as conn:
        if is_valid_platform(platform):
            rows = conn.execute(
                "SELECT * FROM accounts WHERE platform = ? ORDER BY id ASC",
                (platform,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM accounts ORDER BY id ASC").fetchall()
        counts = {
            r["account_id"]: r["cnt"]
            for r in conn.execute(
                "SELECT account_id, COUNT(*) AS cnt FROM conversations GROUP BY account_id"
            ).fetchall()
        }
        host_map = _load_host_map(conn)
    return {"accounts": [_public_account(r, counts.get(r["id"], 0), host_map) for r in rows]}


@router.post("")
def create_account(payload: AccountCreate):
    name = payload.name.strip()
    email = payload.email.strip()
    platform = normalize_platform(payload.platform)
    if not name:
        raise HTTPException(status_code=400, detail="账号名称不能为空")

    cookie_path = ""
    cookie_count = 0
    cookie_updated_at = ""
    cookie_status = "missing"
    cookie_message = ""
    shared_id = payload.reuse_cookie_from_id
    source_mode = "local"
    remote_host_id: int | None = None

    ts = now_str()
    if is_cli_platform(platform):
        shared_id = None
        source_mode = "ssh" if (payload.source_mode or "").strip().lower() == "ssh" else "local"
        if source_mode == "ssh":
            if payload.remote_host_id is not None:
                with get_conn() as conn:
                    h_row = conn.execute(
                        "SELECT id FROM cli_remote_hosts WHERE id = ?",
                        (int(payload.remote_host_id),),
                    ).fetchone()
                if not h_row:
                    raise HTTPException(status_code=404, detail="所选全局 SSH 主机不存在")
                remote_host_id = int(h_row["id"])
            else:
                from app.api.cli_sync import RemoteHostPayload, _validate_remote_host

                host_payload = RemoteHostPayload(
                    name=f"acc-{platform}-{name}",
                    host=payload.ssh_host,
                    port=payload.ssh_port,
                    username=payload.ssh_user,
                    key_path=payload.ssh_key_path,
                    enabled=True,
                )
                _validate_remote_host(host_payload)
                with get_conn() as conn:
                    existing_host = conn.execute(
                        "SELECT id FROM cli_remote_hosts WHERE host = ? AND port = ? AND username = ? ORDER BY id ASC LIMIT 1",
                        (host_payload.host.strip(), int(host_payload.port), host_payload.username.strip()),
                    ).fetchone()
                    if existing_host:
                        remote_host_id = int(existing_host["id"])
                        if host_payload.key_path.strip():
                            conn.execute(
                                "UPDATE cli_remote_hosts SET key_path = ?, updated_at = ? WHERE id = ?",
                                (host_payload.key_path.strip(), ts, remote_host_id),
                            )
                    else:
                        cur_h = conn.execute(
                            """
                            INSERT INTO cli_remote_hosts (
                                name, host, port, username, key_path, enabled, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                            """,
                            (
                                host_payload.name.strip(),
                                host_payload.host.strip(),
                                int(host_payload.port),
                                host_payload.username.strip(),
                                host_payload.key_path.strip(),
                                ts,
                                ts,
                            ),
                        )
                        remote_host_id = int(cur_h.lastrowid)
    elif shared_id is not None:
        with get_conn() as conn:
            src = conn.execute("SELECT * FROM accounts WHERE id = ?", (shared_id,)).fetchone()
        if not src or not src["cookie_path"] or not Path(src["cookie_path"]).exists():
            raise HTTPException(status_code=400, detail="要复用 Cookie 的源账号不存在或尚未上传 Cookie")
        cookie_path = src["cookie_path"]
        cookie_count = src["cookie_count"]
        cookie_updated_at = src["cookie_updated_at"] or ""
        cookie_status = "unchecked"
        cookie_message = f"已复用账号 {src['name']} 的 Cookie，待检测"

    try:
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO accounts (
                    platform, name, email, enabled, source_mode, remote_host_id,
                    cookie_path, shared_cookie_account_id,
                    cookie_count, cookie_updated_at, cookie_status, cookie_message,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    platform,
                    name,
                    email,
                    source_mode,
                    remote_host_id,
                    cookie_path,
                    shared_id,
                    cookie_count,
                    cookie_updated_at,
                    cookie_status,
                    cookie_message,
                    ts,
                    ts,
                ),
            )
            acc_id = cur.lastrowid
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            host_map = _load_host_map(conn)
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():
            raise HTTPException(status_code=409, detail=f"账号名称 '{name}' 已存在") from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    log_event("INFO", "accounts", f"新增账号 [{platform}] (source={source_mode}): {name} ({email or '无邮箱标识'})", event_code="account_created", event_params={"platform": platform, "source": source_mode, "name": name})
    return {"account": _public_account(row, 0, host_map)}


@router.post("/{account_id}/sync-cli")
def sync_cli_account(account_id: int):
    """按 Agent CLI 账号配置的来源（local / ssh）执行拉取同步"""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")
    plat = row["platform"] if "platform" in row.keys() and row["platform"] else "gemini"
    if not is_cli_platform(plat):
        raise HTTPException(status_code=400, detail="该账号不是 Agent CLI 平台")

    keys = row.keys()
    source_mode = row["source_mode"] if "source_mode" in keys and row["source_mode"] else "local"
    remote_host_id = row["remote_host_id"] if "remote_host_id" in keys else None

    if source_mode == "ssh":
        if not remote_host_id:
            raise HTTPException(status_code=400, detail="该账号未关联 SSH 远程主机")
        from app.api.cli_sync import sync_remote_host

        res = sync_remote_host(int(remote_host_id))
        status = "success" if not res.get("pull_errors") else "partial"
        msg = res.get("message") or "SSH 拉取同步完成"
    else:
        from app.platforms.cli_sync import import_cli_sessions

        res = import_cli_sessions(
            base_home=Path.home(),
            device="local",
            platforms=[plat],
            trigger_type="manual",
        )
        if not res.get("ok"):
            raise HTTPException(status_code=409, detail=res.get("error", "导入任务冲突"))
        status = "success" if res.get("failed", 0) == 0 else "partial"
        msg = f"本地发现 {res.get('total_found', 0)} · 新增 {res.get('added', 0)} / 更新 {res.get('updated', 0)} / 未变 {res.get('unchanged', 0)}"

    ts = now_str()
    with get_conn() as conn:
        conn.execute(
            "UPDATE accounts SET last_sync_at = ?, last_sync_status = ?, updated_at = ? WHERE id = ?",
            (ts, status, ts, account_id),
        )
    return {"ok": True, "source_mode": source_mode, "status": status, "message": msg, "result": res}


@router.post("/{account_id}/cookie")
async def upload_cookie(account_id: int, file: UploadFile = File(...)):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")

    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="cookie 文件过大（限制 5MB）")

    import os

    from app.keepalive import (
        build_dbsc_warning_message,
        compute_file_google_session_fingerprint,
        compute_google_session_fingerprint,
        detect_google_dbsc_cookie_names,
        reset_keepalive_state,
    )
    from app.sync_engine import validate_cookie_payload

    platform = (row["platform"] if "platform" in row.keys() and row["platform"] else "gemini")
    dbsc_names: list[str] = []
    session_fp = ""
    shared_with_accounts: list[str] = []
    cookie_path = ""
    count = 0

    if platform in ("gemini", "ai_mode"):
        try:
            cleaned = validate_cookie_payload(raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        count = len(cleaned)
        dbsc_names = detect_google_dbsc_cookie_names(cleaned)
        session_fp = compute_google_session_fingerprint(cleaned)

        # 单一事实源：若已有其他 Google 账号引用相同长周期会话指纹，直接共享同一 cookie_path
        if session_fp:
            with get_conn() as conn:
                others = conn.execute(
                    """
                    SELECT id, name, cookie_path FROM accounts
                    WHERE id != ? AND platform IN ('gemini', 'ai_mode') AND cookie_path != ''
                    ORDER BY id ASC
                    """,
                    (account_id,),
                ).fetchall()
            matched_path = ""
            for o in others:
                op = o["cookie_path"]
                if not op or not Path(op).exists():
                    continue
                if compute_file_google_session_fingerprint(op) == session_fp:
                    if not matched_path:
                        matched_path = op
                    if op == matched_path:
                        shared_with_accounts.append(o["name"])
            if matched_path:
                cookie_path = matched_path
                p = Path(cookie_path)
                tmp = p.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
                os.chmod(tmp, 0o600)
                tmp.replace(p)
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass

    if not cookie_path:
        try:
            cookie_path, count = save_cookie_file(row["name"], raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    reset_keepalive_state(cookie_path)

    has_psidrts = bool(dbsc_names)
    shared_cookie = bool(shared_with_accounts)
    if has_psidrts:
        cookie_msg = build_dbsc_warning_message(dbsc_names)
        if shared_cookie:
            cookie_msg = f"已与 {', '.join(shared_with_accounts)} 共享同一 Google 会话；{cookie_msg}"
    elif shared_cookie:
        cookie_msg = f"已检测到与 {', '.join(shared_with_accounts)} 为同一 Google 会话，已共享 Cookie 文件，待检测"
    else:
        cookie_msg = "已上传，待检测"

    ts = now_str()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE accounts
            SET cookie_path = ?, cookie_count = ?, cookie_updated_at = ?,
                cookie_status = 'unchecked', cookie_message = ?, updated_at = ?
            WHERE id = ?
            """,
            (cookie_path, count, ts, cookie_msg, ts, account_id),
        )
        updated = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        cnt = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ?", (account_id,)
        ).fetchone()[0]

    log_event(
        "INFO",
        "accounts",
        f"账号 {row['name']} 上传/更新 cookie（共 {count} 条，权限已设为 600）",
        event_code="account_cookie_uploaded",
        event_params={"account": row["name"], "count": count},
    )
    resp: dict[str, Any] = {
        "ok": True,
        "cookie_count": count,
        "has_psidrts": has_psidrts,
        "dbsc_cookie_names": dbsc_names,
        "shared_cookie": shared_cookie,
        "shared_with_accounts": shared_with_accounts,
        "session_fingerprint": session_fp[:12] if session_fp else "",
        "account": _public_account(updated, cnt),
    }
    if shared_cookie:
        log_event(
            "INFO",
            "accounts",
            f"Account {row['name']} shares Google session fp={session_fp[:12]} with [{', '.join(shared_with_accounts)}]; reused single cookie file",
            event_code="account_cookie_shared_session",
            event_params={
                "account": row["name"],
                "shared_with": ", ".join(shared_with_accounts),
                "fingerprint": session_fp[:12],
            },
        )
    if has_psidrts:
        joined = ",".join(dbsc_names)
        resp.update(
            {
                "warning_code": "cookie_dbsc_bound",
                "warning_params": {"cookies": joined},
                "warning": cookie_msg,
            }
        )
        log_event(
            "WARNING",
            "accounts",
            f"Account {row['name']} uploaded DBSC device-bound cookies ({joined}); server keepalive cannot prevent ~1-2h expiry",
            event_code="account_cookie_dbsc_detected",
            event_params={"account": row["name"], "cookies": joined},
        )
    return resp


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
    log_event("INFO", "accounts", f"账号 {row['name']} 已{'启用' if payload.enabled else '停用'}", event_code="account_toggled", event_params={"account": row["name"], "enabled": payload.enabled})
    return {"account": _public_account(updated, cnt)}


@router.delete("/{account_id}")
def delete_account(account_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="账号不存在")
        cookie_path = row["cookie_path"]
        shared_id = row["shared_cookie_account_id"] if "shared_cookie_account_id" in row.keys() else None
        # 若有其他账号正在共享同一 cookie_path，则不删除源文件
        other_refs = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE cookie_path = ? AND id != ?",
            (cookie_path, account_id),
        ).fetchone()[0] if cookie_path else 0
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))

    if cookie_path and not shared_id and other_refs == 0:
        try:
            Path(cookie_path).unlink(missing_ok=True)
        except OSError:
            pass
    log_event("INFO", "accounts", f"已删除账号 {row['name']}", event_code="account_deleted", event_params={"account": row["name"]})
    return {"ok": True}
