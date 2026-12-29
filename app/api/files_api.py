"""Local File Ingestion API (MarkItDown -> Markdown)."""
from __future__ import annotations

import json
import urllib.parse
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.db import get_conn, now_str
from app.logging_util import log_event
from app.platforms.files_ingest import (
    PLATFORM_ID,
    collect_hashes_for_conversations,
    get_job,
    get_latest_job,
    get_original_disk_path,
    load_files_settings,
    recalculate_and_gc_originals,
    request_stop_job,
    save_files_settings,
    start_ingest_job,
)

router = APIRouter(prefix="/api/files", tags=["files"])


class FileAccountCreate(BaseModel):
    name: str
    email: str = ""
    enabled: bool = True


class FileAccountUpdate(BaseModel):
    name: str | None = None
    email: str | None = None
    enabled: bool | None = None


class FileSettingsUpdate(BaseModel):
    max_upload_mb: int | None = None
    zip_max_files: int | None = None
    zip_max_single_mb: int | None = None
    zip_max_total_mb: int | None = None


class RevokeBlocklistRequest(BaseModel):
    blocklist_id: int


def _err(code: str, message: str = "", params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"code": code, "message": message or code, "params": params or {}}


@router.get("/settings")
def api_get_files_settings():
    return {"settings": load_files_settings()}


@router.put("/settings")
def api_update_files_settings(payload: FileSettingsUpdate):
    cfg = save_files_settings(payload.model_dump(exclude_none=True))
    return {
        "ok": True,
        "settings": cfg,
        "message_code": "files_settings_saved",
        "message_params": {},
    }


@router.get("/accounts")
def api_list_file_accounts():
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.name, a.email, a.enabled, a.last_sync_at, a.last_sync_status,
                   a.created_at, a.updated_at,
                   (SELECT COUNT(*) FROM conversations c
                    WHERE c.platform = ? AND c.account_id = a.id
                      AND (c.deleted_at IS NULL OR c.deleted_at = '')) AS file_count,
                   (SELECT COUNT(*) FROM conversations c
                    WHERE c.platform = ? AND c.account_id = a.id
                      AND (c.deleted_at IS NOT NULL AND c.deleted_at != '')) AS trash_count
            FROM accounts a
            WHERE a.platform = ?
            ORDER BY a.id ASC
            """,
            (PLATFORM_ID, PLATFORM_ID, PLATFORM_ID),
        ).fetchall()
    items = [dict(r) for r in rows]
    for it in items:
        it["enabled"] = bool(it["enabled"])
    return {"items": items, "total": len(items)}


@router.post("/accounts")
def api_create_file_account(payload: FileAccountCreate):
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail=_err("files_account_name_required", "Account name is required"))
    ts = now_str()
    with get_conn() as conn:
        dup = conn.execute("SELECT id FROM accounts WHERE name = ?", (name,)).fetchone()
        if dup:
            raise HTTPException(status_code=400, detail=_err("files_account_name_exists", "Account name already exists"))
        cur = conn.execute(
            """
            INSERT INTO accounts (
                platform, name, email, enabled, source_mode, cookie_status,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'local', 'valid', ?, ?)
            """,
            (PLATFORM_ID, name, (payload.email or "").strip(), 1 if payload.enabled else 0, ts, ts),
        )
        acc_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
    log_event(
        "INFO",
        "files",
        f"Created file library account: {name} (id={acc_id})",
        event_code="files_account_created",
        event_params={"name": name, "id": acc_id},
    )
    return {
        "ok": True,
        "account": {**dict(row), "enabled": bool(row["enabled"]), "file_count": 0, "trash_count": 0},
        "message_code": "files_account_created",
        "message_params": {"name": name},
    }


@router.put("/accounts/{account_id}")
def api_update_file_account(account_id: int, payload: FileAccountUpdate):
    ts = now_str()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE id = ? AND platform = ?",
            (account_id, PLATFORM_ID),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=_err("files_account_not_found", "File library not found"))
        new_name = (payload.name.strip() if payload.name is not None else row["name"])
        if not new_name:
            raise HTTPException(status_code=400, detail=_err("files_account_name_required", "Account name is required"))
        if new_name != row["name"]:
            dup = conn.execute("SELECT id FROM accounts WHERE name = ? AND id != ?", (new_name, account_id)).fetchone()
            if dup:
                raise HTTPException(status_code=400, detail=_err("files_account_name_exists", "Account name already exists"))
        new_email = payload.email.strip() if payload.email is not None else row["email"]
        new_enabled = (1 if payload.enabled else 0) if payload.enabled is not None else row["enabled"]
        conn.execute(
            "UPDATE accounts SET name = ?, email = ?, enabled = ?, updated_at = ? WHERE id = ?",
            (new_name, new_email, new_enabled, ts, account_id),
        )
        updated = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return {
        "ok": True,
        "account": {**dict(updated), "enabled": bool(updated["enabled"])},
        "message_code": "files_account_updated",
        "message_params": {"name": new_name},
    }


@router.delete("/accounts/{account_id}")
def api_delete_file_account(account_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, name FROM accounts WHERE id = ? AND platform = ?",
            (account_id, PLATFORM_ID),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=_err("files_account_not_found", "File library not found"))
        crows = conn.execute(
            "SELECT id, file_path FROM conversations WHERE platform = ? AND account_id = ?",
            (PLATFORM_ID, account_id),
        ).fetchall()
        conv_ids = [int(r["id"]) for r in crows]
        file_paths = [r["file_path"] for r in crows if r["file_path"]]
        hashes = collect_hashes_for_conversations(conv_ids)
        conn.execute("DELETE FROM deleted_blocklist WHERE platform = ? AND account_id = ?", (PLATFORM_ID, account_id))
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))

    from pathlib import Path

    for fp in file_paths:
        try:
            Path(fp).unlink(missing_ok=True)
        except OSError:
            pass
    recalculate_and_gc_originals(hashes)
    log_event(
        "INFO",
        "files",
        f"Deleted file library account: {row['name']} (id={account_id})",
        event_code="files_account_deleted",
        event_params={"name": row["name"], "id": account_id},
    )
    return {
        "ok": True,
        "message_code": "files_account_deleted",
        "message_params": {"name": row["name"]},
    }


@router.post("/upload")
async def api_upload_files(
    account_id: int = Form(...),
    confirm_restore: bool = Form(False),
    files: list[UploadFile] = File(...),
):
    if not files:
        raise HTTPException(status_code=400, detail=_err("files_required", "Please select at least one file"))
    with get_conn() as conn:
        acc = conn.execute(
            "SELECT id, name, enabled FROM accounts WHERE id = ? AND platform = ?",
            (account_id, PLATFORM_ID),
        ).fetchone()
    if not acc:
        raise HTTPException(status_code=404, detail=_err("files_account_not_found", "File library not found"))

    cfg = load_files_settings()
    max_single_bytes = cfg["max_upload_mb"] * 1024 * 1024
    # Read uploaded payloads with soft cap +1 byte so we can report oversized files cleanly in the job table
    items: list[tuple[str, bytes]] = []
    for uf in files:
        fname = uf.filename or "unnamed"
        raw = await uf.read(max_single_bytes + 1)
        items.append((fname, raw))

    job = start_ingest_job(
        account_id=int(acc["id"]),
        account_name=str(acc["name"]),
        items=items,
        confirm_restore=confirm_restore,
    )
    return {
        "ok": True,
        "job": job,
    }


@router.get("/jobs/latest")
def api_get_latest_job(account_id: int | None = Query(None)):
    job = get_latest_job(account_id=account_id)
    return {"job": job}


@router.get("/jobs/{job_id}")
def api_get_job(job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=_err("files_job_not_found", "Ingest job not found"))
    return {"job": job}


@router.post("/jobs/{job_id}/stop")
def api_stop_job(job_id: str):
    job = request_stop_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=_err("files_job_not_found", "Ingest job not found"))
    return {"ok": True, "job": job}


@router.get("/items/{conv_id}")
def api_get_file_item(conv_id: int):
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT c.*, a.name AS account_name
            FROM conversations c
            JOIN accounts a ON a.id = c.account_id
            WHERE c.id = ? AND c.platform = ?
            """,
            (conv_id, PLATFORM_ID),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=_err("files_item_not_found", "File entry not found"))
        versions = [
            dict(vr)
            for vr in conn.execute(
                """
                SELECT id, version_no, filename, sha256, ext, size_bytes, converted_at, status
                FROM file_versions
                WHERE conversation_id = ?
                ORDER BY version_no DESC, id DESC
                """,
                (conv_id,),
            ).fetchall()
        ]
    meta: dict[str, Any] = {}
    try:
        meta = json.loads(row["extra_meta"] or "{}")
    except Exception:
        meta = {}
    return {
        "item": {
            "id": row["id"],
            "account_id": row["account_id"],
            "account_name": row["account_name"],
            "cid": row["cid"],
            "title": row["title"],
            "conv_date": row["conv_date"],
            "change_status": row["change_status"],
            "deleted_at": row["deleted_at"] or "",
            "meta": meta,
            "versions": versions,
        }
    }


@router.get("/items/{conv_id}/download")
def api_download_original(conv_id: int, sha256: str | None = Query(None)):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, title, extra_meta FROM conversations WHERE id = ? AND platform = ?",
            (conv_id, PLATFORM_ID),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=_err("files_item_not_found", "File entry not found"))
        meta: dict[str, Any] = {}
        try:
            meta = json.loads(row["extra_meta"] or "{}")
        except Exception:
            meta = {}
        target_sha = (sha256 or meta.get("sha256") or "").strip().lower()
        target_name = str(meta.get("original_filename") or row["title"] or "download")
        if not target_sha:
            raise HTTPException(status_code=404, detail=_err("files_original_not_found", "Original file hash missing"))

        # Validate that requested sha256 belongs to this entry (current or historical version)
        if sha256:
            current_sha = str(meta.get("sha256") or "").lower()
            if target_sha != current_sha:
                ver = conn.execute(
                    "SELECT filename FROM file_versions WHERE conversation_id = ? AND sha256 = ? LIMIT 1",
                    (conv_id, target_sha),
                ).fetchone()
                if not ver:
                    raise HTTPException(status_code=403, detail=_err("files_version_forbidden", "Requested hash does not belong to this entry"))
                target_name = str(ver["filename"] or target_name)

        orig = conn.execute(
            "SELECT storage_rel_path, ext FROM file_originals WHERE sha256 = ?",
            (target_sha,),
        ).fetchone()
    if not orig:
        raise HTTPException(status_code=404, detail=_err("files_original_not_found", "Original file record not found"))

    disk_path = get_original_disk_path(orig["storage_rel_path"])
    if not disk_path.exists():
        raise HTTPException(status_code=404, detail=_err("files_original_missing_disk", "Original file missing on disk"))

    download_name = target_name.split("/")[-1].strip() or "download"
    ascii_fallback = download_name.encode("ascii", errors="ignore").decode("ascii") or "download"
    ascii_fallback = ascii_fallback.replace('"', "").replace("\r", "").replace("\n", "")
    quoted_utf8 = urllib.parse.quote(download_name, safe="")
    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted_utf8}",
        "X-Content-Type-Options": "nosniff",
    }
    return FileResponse(path=str(disk_path), media_type="application/octet-stream", headers=headers)


@router.post("/items/{conv_id}/restore-deleted")
def api_restore_deleted_file(conv_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, account_id, cid, title FROM conversations WHERE id = ? AND platform = ?",
            (conv_id, PLATFORM_ID),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=_err("files_item_not_found", "File entry not found"))
        conn.execute("UPDATE conversations SET deleted_at = '' WHERE id = ?", (conv_id,))
        conn.execute(
            "DELETE FROM deleted_blocklist WHERE platform = ? AND account_id = ? AND cid = ?",
            (PLATFORM_ID, row["account_id"], row["cid"]),
        )
    log_event(
        "INFO",
        "files",
        f"Restored previously deleted file entry: {row['title']} ({row['cid']})",
        event_code="files_restored_deleted",
        event_params={"id": conv_id, "cid": row["cid"]},
    )
    return {"ok": True, "id": conv_id}


@router.post("/blocklist/revoke")
def api_revoke_blocklist(payload: RevokeBlocklistRequest):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, cid FROM deleted_blocklist WHERE id = ? AND platform = ?",
            (payload.blocklist_id, PLATFORM_ID),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=_err("blocklist_not_found", "Blocklist entry not found"))
        conn.execute("DELETE FROM deleted_blocklist WHERE id = ?", (payload.blocklist_id,))
    log_event(
        "INFO",
        "files",
        f"Revoked deleted blocklist entry for files: {row['cid']}",
        event_code="blocklist_revoked",
        event_params={"platform": PLATFORM_ID, "cid": row["cid"]},
    )
    return {"ok": True, "blocklist_id": payload.blocklist_id}
