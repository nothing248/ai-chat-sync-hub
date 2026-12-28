"""WebDAV Notes 管理 API：配置目录、生成/重置凭证 Endpoint、启停与手动扫描索引"""
from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.db import get_conn, now_str
from app.logging_util import log_event
from app.platforms.webdav_notes import (
    generate_secret_password,
    hash_password,
    resolve_endpoint_root_dir,
    sanitize_slug,
    scan_webdav_account,
)

router = APIRouter(prefix="/api/webdav", tags=["webdav"])


class WebDAVCreateRequest(BaseModel):
    name: str
    root_dir: str = ""
    slug: str = ""
    username: str = ""
    allow_write: bool = True


class WebDAVUpdateRequest(BaseModel):
    root_dir: str | None = None
    enabled: bool | None = None
    allow_write: bool | None = None


def _build_endpoint_url(request: Request, slug: str) -> str:
    base = str(request.base_url).rstrip("/")
    return f"{base}/webdav/{slug}/"


def _collect_folder_counts(account_id: int) -> list[dict[str, Any]]:
    import json
    from collections import Counter

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT extra_meta FROM conversations
            WHERE account_id = ? AND platform = 'webdav'
              AND (deleted_at IS NULL OR deleted_at = '')
            """,
            (account_id,),
        ).fetchall()
    counts: Counter[str] = Counter()
    for r in rows:
        try:
            meta = json.loads(r["extra_meta"] or "{}")
            rel = str(meta.get("rel_path") or "").strip("/")
        except Exception:
            rel = ""
        if not rel:
            continue
        if "/" in rel:
            folder = rel.rsplit("/", 1)[0] + "/"
        else:
            folder = "/"
        counts[folder] += 1
    return [{"path": k, "count": v} for k, v in sorted(counts.items(), key=lambda x: x[0])]


def _serialize_endpoint(row: dict[str, Any], request: Request) -> dict[str, Any]:
    slug = row["slug"]
    folders = _collect_folder_counts(int(row["account_id"]))
    return {
        "id": row["id"],
        "account_id": row["account_id"],
        "account_name": row.get("account_name", ""),
        "slug": slug,
        "endpoint_url": _build_endpoint_url(request, slug),
        "endpoint_path": f"/webdav/{slug}/",
        "username": row["username"],
        "root_dir": row["root_dir"],
        "enabled": bool(row.get("enabled", 1)),
        "allow_write": bool(row.get("allow_write", 1)),
        "note_count": int(row.get("note_count") or 0),
        "folders": folders,
        "last_access_at": row.get("last_access_at") or "",
        "last_write_at": row.get("last_write_at") or "",
        "last_sync_at": row.get("last_sync_at") or "",
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
    }


def _get_endpoint_row(endpoint_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT e.*, a.name AS account_name, a.last_sync_at,
                   (SELECT COUNT(*) FROM conversations c
                    WHERE c.account_id = e.account_id AND c.platform = 'webdav'
                      AND (c.deleted_at IS NULL OR c.deleted_at = '')) AS note_count
            FROM webdav_endpoints e
            JOIN accounts a ON a.id = e.account_id
            WHERE e.id = ?
            """,
            (endpoint_id,),
        ).fetchone()
    if not row:
        raise HTTPException(
            status_code=404,
            detail={"code": "webdav_endpoint_not_found", "message": "WebDAV endpoint not found"},
        )
    return dict(row)


@router.post("/scan-all")
def scan_all_endpoints():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, account_id FROM webdav_endpoints WHERE enabled = 1 ORDER BY id ASC"
        ).fetchall()
    total_found = 0
    added = 0
    updated = 0
    unchanged = 0
    removed = 0
    for r in rows:
        res = scan_webdav_account(int(r["account_id"]), trigger_type="manual")
        total_found += int(res.get("total") or res.get("total_found") or 0)
        added += int(res.get("added") or 0)
        updated += int(res.get("updated") or 0)
        unchanged += int(res.get("unchanged") or 0)
        removed += int(res.get("removed") or 0)
    return {
        "ok": True,
        "endpoints": len(rows),
        "total_found": total_found,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "removed": removed,
        "message_code": "webdav_scan_all_done",
        "message_params": {
            "total": total_found,
            "added": added,
            "updated": updated,
        },
    }


@router.post("/accounts/{account_id}/scan")
def scan_by_account(account_id: int):
    res = scan_webdav_account(account_id, trigger_type="manual")
    total = int(res.get("total") or res.get("total_found") or 0)
    added = int(res.get("added") or 0)
    updated = int(res.get("updated") or 0)
    return {
        "ok": True,
        "total": total,
        "total_found": total,
        "added": added,
        "updated": updated,
        "unchanged": int(res.get("unchanged") or 0),
        "removed": int(res.get("removed") or 0),
        "message_code": "webdav_scan_all_done",
        "message_params": {"total": total, "added": added, "updated": updated},
    }


@router.get("/endpoints")
def list_endpoints(request: Request):
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT e.*, a.name AS account_name, a.last_sync_at,
                   (SELECT COUNT(*) FROM conversations c
                    WHERE c.account_id = e.account_id AND c.platform = 'webdav'
                      AND (c.deleted_at IS NULL OR c.deleted_at = '')) AS note_count
            FROM webdav_endpoints e
            JOIN accounts a ON a.id = e.account_id
            ORDER BY e.id ASC
            """
        ).fetchall()
    return {"items": [_serialize_endpoint(dict(r), request) for r in rows]}


@router.post("/endpoints")
def create_endpoint(payload: WebDAVCreateRequest, request: Request):
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(
            status_code=400,
            detail={"code": "webdav_name_required", "message": "Name is required"},
        )

    slug = sanitize_slug(payload.slug or name)
    username = (payload.username or "").strip() or f"wd_{secrets.token_hex(4)}"
    raw_password = generate_secret_password(20)
    pw_hash, pw_salt = hash_password(raw_password)

    try:
        root_dir = resolve_endpoint_root_dir(payload.root_dir, slug)
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "webdav_dir_invalid", "message": str(exc)},
        )

    now_ts = now_str()
    with get_conn() as conn:
        dup_slug = conn.execute("SELECT 1 FROM webdav_endpoints WHERE slug = ?", (slug,)).fetchone()
        if dup_slug:
            slug = f"{slug[:40]}-{secrets.token_hex(3)}"
        candidate_acc = name
        dup_acc = conn.execute("SELECT 1 FROM accounts WHERE name = ?", (candidate_acc,)).fetchone()
        if dup_acc:
            candidate_acc = f"webdav-{slug}"
        cur_acc = conn.execute(
            """
            INSERT INTO accounts (
                platform, name, email, enabled, source_mode, cookie_count,
                cookie_status, cookie_checked_at, cookie_message, created_at, updated_at
            ) VALUES ('webdav', ?, ?, 1, 'local', 1, 'valid', ?, ?, ?, ?)
            """,
            (
                candidate_acc,
                username,
                now_ts,
                f"WebDAV endpoint ready (/webdav/{slug}/)",
                now_ts,
                now_ts,
            ),
        )
        account_id = int(cur_acc.lastrowid)
        cur_ep = conn.execute(
            """
            INSERT INTO webdav_endpoints (
                account_id, slug, username, password_hash, password_salt,
                root_dir, enabled, allow_write, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                account_id,
                slug,
                username,
                pw_hash,
                pw_salt,
                str(root_dir),
                1 if payload.allow_write else 0,
                now_ts,
                now_ts,
            ),
        )
        ep_id = int(cur_ep.lastrowid)

    # 若目录中已有笔记，自动完成首次索引
    scan_res = scan_webdav_account(account_id, trigger_type="init")
    ep_data = _serialize_endpoint(_get_endpoint_row(ep_id), request)
    log_event(
        "INFO",
        "webdav",
        f"Created WebDAV endpoint {ep_data['account_name']} (slug={slug}, dir={root_dir})",
        event_code="webdav_endpoint_created",
        event_params={"account": ep_data["account_name"], "slug": slug, "dir": str(root_dir)},
    )
    return {
        "ok": True,
        "endpoint": ep_data,
        "credentials": {
            "endpoint_url": ep_data["endpoint_url"],
            "username": username,
            "password": raw_password,
        },
        "scan": scan_res,
    }


@router.put("/endpoints/{endpoint_id}")
def update_endpoint(endpoint_id: int, payload: WebDAVUpdateRequest, request: Request):
    ep = _get_endpoint_row(endpoint_id)
    updates: list[str] = []
    params: list[Any] = []
    new_root = ep["root_dir"]

    if payload.root_dir is not None:
        try:
            resolved = resolve_endpoint_root_dir(payload.root_dir, ep["slug"])
            new_root = str(resolved)
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "webdav_dir_invalid", "message": str(exc)},
            )
        updates.append("root_dir = ?")
        params.append(new_root)

    if payload.enabled is not None:
        updates.append("enabled = ?")
        params.append(1 if payload.enabled else 0)
        with get_conn() as conn:
            conn.execute(
                "UPDATE accounts SET enabled = ?, updated_at = ? WHERE id = ?",
                (1 if payload.enabled else 0, now_str(), ep["account_id"]),
            )

    if payload.allow_write is not None:
        updates.append("allow_write = ?")
        params.append(1 if payload.allow_write else 0)

    if updates:
        updates.append("updated_at = ?")
        params.append(now_str())
        params.append(endpoint_id)
        with get_conn() as conn:
            conn.execute(f"UPDATE webdav_endpoints SET {', '.join(updates)} WHERE id = ?", params)

    log_event(
        "INFO",
        "webdav",
        f"Updated WebDAV endpoint {ep['account_name']} (slug={ep['slug']})",
        event_code="webdav_endpoint_updated",
        event_params={"account": ep["account_name"], "slug": ep["slug"]},
    )
    return {"ok": True, "endpoint": _serialize_endpoint(_get_endpoint_row(endpoint_id), request)}


@router.post("/endpoints/{endpoint_id}/rotate")
def rotate_credentials(endpoint_id: int, request: Request):
    ep = _get_endpoint_row(endpoint_id)
    raw_password = generate_secret_password(20)
    pw_hash, pw_salt = hash_password(raw_password)
    now_ts = now_str()
    with get_conn() as conn:
        conn.execute(
            "UPDATE webdav_endpoints SET password_hash = ?, password_salt = ?, updated_at = ? WHERE id = ?",
            (pw_hash, pw_salt, now_ts, endpoint_id),
        )
    ep_data = _serialize_endpoint(_get_endpoint_row(endpoint_id), request)
    log_event(
        "INFO",
        "webdav",
        f"Rotated WebDAV credentials for {ep['account_name']} (slug={ep['slug']})",
        event_code="webdav_credentials_rotated",
        event_params={"account": ep["account_name"], "slug": ep["slug"]},
    )
    return {
        "ok": True,
        "endpoint": ep_data,
        "credentials": {
            "endpoint_url": ep_data["endpoint_url"],
            "username": ep_data["username"],
            "password": raw_password,
        },
    }


@router.post("/endpoints/{endpoint_id}/scan")
def trigger_scan(endpoint_id: int, request: Request):
    ep = _get_endpoint_row(endpoint_id)
    res = scan_webdav_account(int(ep["account_id"]), trigger_type="manual")
    return {
        "ok": True,
        "scan": res,
        "endpoint": _serialize_endpoint(_get_endpoint_row(endpoint_id), request),
    }


@router.delete("/endpoints/{endpoint_id}")
def delete_endpoint(endpoint_id: int):
    ep = _get_endpoint_row(endpoint_id)
    # 仅删除数据库记录（Endpoint、账号与索引），保留用户磁盘目录防止误删笔记
    with get_conn() as conn:
        conn.execute("DELETE FROM webdav_endpoints WHERE id = ?", (endpoint_id,))
        conn.execute("DELETE FROM accounts WHERE id = ?", (ep["account_id"],))
    log_event(
        "INFO",
        "webdav",
        f"Deleted WebDAV endpoint {ep['account_name']} (slug={ep['slug']})",
        event_code="webdav_endpoint_deleted",
        event_params={"account": ep["account_name"], "slug": ep["slug"]},
    )
    return {"ok": True, "kept_dir": str(Path(ep["root_dir"]))}
