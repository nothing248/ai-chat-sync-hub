"""Aggregated Web Fetch multi-account management, ordering & batch execution API."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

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
