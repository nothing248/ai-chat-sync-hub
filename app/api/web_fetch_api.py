"""Aggregated Web Fetch multi-account management, ordering & batch execution API."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.platforms.bookmarks import (
    commit_import_job,
    create_import_job,
    get_job_detail,
    get_latest_job,
    list_job_item_ids_for_selection,
    list_job_items,
    reprobe_conversations,
    start_probe_job,
    stop_job,
)
from app.platforms.web_fetch import (
    PROVIDER_META,
    PROVIDER_TYPES,
    batch_fetch_urls,
    create_account,
    delete_account,
    list_accounts,
    load_sync_settings,
    reorder_accounts,
    save_sync_settings,
    toggle_account,
    update_account,
)

router = APIRouter(prefix="/api/web-fetch", tags=["web-fetch"])


class WebFetchAccountCreate(BaseModel):
    name: str
    type: str
    enabled: bool = True
    api_key: str = ""
    endpoint: str = ""
    base_url: str = ""
    model: str = ""


class WebFetchAccountUpdate(BaseModel):
    name: str | None = None
    type: str | None = None
    enabled: bool | None = None
    api_key: str | None = None
    endpoint: str | None = None
    base_url: str | None = None
    model: str | None = None


class WebFetchAccountToggle(BaseModel):
    enabled: bool


class WebFetchReorderRequest(BaseModel):
    ids: list[str] = Field(default_factory=list)


class WebFetchSyncSettingsUpdate(BaseModel):
    min_chars: int | None = None
    timeout_seconds: int | None = None


class WebFetchBatchRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)


def _err_detail(code: str, fallback: str = "") -> dict[str, Any]:
    return {"code": code, "message": fallback or code, "params": {}}


@router.get("/meta")
def get_webfetch_meta():
    return {
        "types": PROVIDER_TYPES,
        "providers": [PROVIDER_META[t] for t in PROVIDER_TYPES],
    }


@router.get("/accounts")
def api_list_accounts():
    items = list_accounts(masked=True)
    enabled_items = [a for a in items if a["enabled"]]
    return {
        "items": items,
        "total": len(items),
        "enabled_count": len(enabled_items),
        "enabled_order": [
            {"id": a["id"], "order": a["order"], "name": a["name"], "type": a["type"]}
            for a in enabled_items
        ],
    }


@router.post("/accounts")
def api_create_account(payload: WebFetchAccountCreate):
    try:
        acc = create_account(payload.model_dump())
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(status_code=400, detail=_err_detail(code)) from exc
    return {
        "ok": True,
        "account": acc,
        "message_code": "wf_account_created",
        "message_params": {"name": acc["name"], "type": acc["type"]},
    }


# Note: must be declared before /{account_id} routes so "reorder" is matched literally.
@router.put("/accounts/reorder")
def api_reorder_accounts(payload: WebFetchReorderRequest):
    try:
        items = reorder_accounts(payload.ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err_detail(str(exc))) from exc
    return {
        "ok": True,
        "items": items,
        "message_code": "wf_accounts_reordered",
        "message_params": {"count": len(items)},
    }


@router.put("/accounts/{account_id}")
def api_update_account(account_id: str, payload: WebFetchAccountUpdate):
    try:
        acc = update_account(account_id, payload.model_dump(exclude_unset=True))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err_detail(str(exc))) from exc
    return {
        "ok": True,
        "account": acc,
        "message_code": "wf_account_updated",
        "message_params": {"name": acc["name"]},
    }


@router.patch("/accounts/{account_id}/toggle")
def api_toggle_account(account_id: str, payload: WebFetchAccountToggle):
    try:
        acc = toggle_account(account_id, payload.enabled)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc
    return {
        "ok": True,
        "account": acc,
        "message_code": "wf_account_enabled" if acc["enabled"] else "wf_account_disabled",
        "message_params": {"name": acc["name"]},
    }


@router.delete("/accounts/{account_id}")
def api_delete_account(account_id: str):
    try:
        removed = delete_account(account_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc
    return {
        "ok": True,
        "deleted": removed,
        "message_code": "wf_account_deleted",
        "message_params": {"name": removed["name"]},
    }


@router.get("/sync-settings")
def api_get_sync_settings():
    cfg = load_sync_settings()
    items = list_accounts(masked=True)
    enabled_items = [a for a in items if a["enabled"]]
    return {
        "settings": cfg,
        "enabled_count": len(enabled_items),
        "enabled_order": [
            {"id": a["id"], "order": a["order"], "name": a["name"], "type": a["type"]}
            for a in enabled_items
        ],
    }


@router.put("/sync-settings")
def api_update_sync_settings(payload: WebFetchSyncSettingsUpdate):
    cfg = save_sync_settings(payload.model_dump(exclude_none=True))
    return {
        "ok": True,
        "settings": cfg,
        "message_code": "wf_config_saved",
        "message_params": {},
    }


@router.get("/config")
def api_get_config_compat():
    """Read-only compatibility endpoint (never exposes full API keys)."""
    cfg = load_sync_settings()
    items = list_accounts(masked=True)
    return {
        "providers": PROVIDER_TYPES,
        "config": {
            "min_chars": cfg["min_chars"],
            "timeout_seconds": cfg["timeout_seconds"],
            "priority": [a["type"] for a in items if a["enabled"]],
        },
        "accounts": items,
    }


@router.post("/batch")
async def run_webfetch_batch(payload: WebFetchBatchRequest):
    raw_urls = [u.strip() for u in (payload.urls or []) if u and u.strip()]
    if not raw_urls:
        raise HTTPException(
            status_code=400,
            detail=_err_detail("wf_urls_required", "Please provide at least one URL"),
        )
    if len(raw_urls) > 100:
        raise HTTPException(
            status_code=400,
            detail=_err_detail("wf_too_many_urls", "Maximum 100 URLs per batch"),
        )
    try:
        return await batch_fetch_urls(raw_urls)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err_detail(str(exc))) from exc


# ---------------- Bookmark Import & Liveness Probe APIs ----------------


class BookmarkProbeStartRequest(BaseModel):
    concurrency: int | None = None
    timeout_seconds: int | None = None


class BookmarkCommitRequest(BaseModel):
    selected_ids: list[int] = Field(default_factory=list)
    selection_mode: str | None = None
    save_unselected_metadata: bool = True


class WebFetchReprobeRequest(BaseModel):
    conv_ids: list[int] = Field(default_factory=list)
    concurrency: int = 10
    timeout_seconds: int = 8


@router.post("/bookmarks/parse")
async def api_bookmarks_parse(
    file: UploadFile = File(...),
    concurrency: int = Form(10),
    timeout_seconds: int = Form(8),
):
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail=_err_detail("bm_file_empty"))
    if len(raw_bytes) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail=_err_detail("bm_file_too_large"))
    try:
        raw_html = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raw_html = raw_bytes.decode("latin-1", errors="replace")
    job = create_import_job(
        raw_html,
        filename=file.filename or "bookmarks.html",
        concurrency=concurrency,
        timeout_seconds=timeout_seconds,
    )
    return {
        "ok": True,
        "job": job,
        "message_code": "bm_parsed",
        "message_params": {
            "raw": job["total_raw"],
            "unique": job["unique_count"],
            "skipped": job["skipped_non_http"],
            "existing": job["existing_duplicates"],
            "new": job["new_count"],
        },
    }


@router.get("/bookmarks/jobs/latest")
def api_bookmarks_latest_job():
    job = get_latest_job()
    return {"ok": True, "job": job}


@router.get("/bookmarks/jobs/{job_id}")
def api_bookmarks_get_job(job_id: str):
    try:
        job = get_job_detail(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc
    return {"ok": True, "job": job}


@router.get("/bookmarks/jobs/{job_id}/items")
def api_bookmarks_list_items(
    job_id: str,
    status: str | None = None,
    drift: bool | None = None,
    folder: str | None = None,
    keyword: str | None = None,
    existing: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    try:
        get_job_detail(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc
    return list_job_items(
        job_id,
        status=status,
        drift=drift,
        folder=folder,
        keyword=keyword,
        existing=existing,
        limit=limit,
        offset=offset,
    )


@router.get("/bookmarks/jobs/{job_id}/selectable-ids")
def api_bookmarks_selectable_ids(job_id: str, mode: str = "recommended"):
    try:
        get_job_detail(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc
    ids = list_job_item_ids_for_selection(job_id, mode=mode)
    return {"ok": True, "ids": ids, "count": len(ids)}


@router.post("/bookmarks/jobs/{job_id}/probe")
async def api_bookmarks_start_probe(job_id: str, payload: BookmarkProbeStartRequest | None = None):
    req = payload or BookmarkProbeStartRequest()
    try:
        job = start_probe_job(
            job_id,
            concurrency=req.concurrency,
            timeout_seconds=req.timeout_seconds,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc
    return {
        "ok": True,
        "job": job,
        "message_code": "bm_probe_started",
        "message_params": {"job_id": job_id},
    }


@router.post("/bookmarks/jobs/{job_id}/stop")
async def api_bookmarks_stop_job(job_id: str):
    try:
        job = stop_job(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc
    return {
        "ok": True,
        "job": job,
        "message_code": "bm_stop_requested",
        "message_params": {"job_id": job_id},
    }


@router.post("/bookmarks/jobs/{job_id}/commit")
async def api_bookmarks_commit(job_id: str, payload: BookmarkCommitRequest):
    ids = list(payload.selected_ids or [])
    if payload.selection_mode in ("recommended", "all_new"):
        ids = list_job_item_ids_for_selection(job_id, mode=payload.selection_mode)
    try:
        return commit_import_job(
            job_id,
            ids,
            save_unselected_metadata=payload.save_unselected_metadata,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=_err_detail(str(exc))) from exc


@router.post("/reprobe")
async def api_webfetch_reprobe(payload: WebFetchReprobeRequest):
    try:
        return await reprobe_conversations(
            payload.conv_ids,
            concurrency=payload.concurrency,
            timeout_seconds=payload.timeout_seconds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err_detail(str(exc))) from exc
