"""Aggregated Web Fetch management & batch execution API."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.logging_util import log_event
from app.platforms.web_fetch import (
    ALL_PROVIDERS,
    batch_fetch_urls,
    load_config,
    save_config,
)

router = APIRouter(prefix="/api/web-fetch", tags=["web-fetch"])


class WebFetchConfigUpdate(BaseModel):
    priority: list[str] | None = None
    min_chars: int | None = None
    timeout_seconds: int | None = None
    jina_api_key: str | None = None
    firecrawl_endpoint: str | None = None
    firecrawl_api_key: str | None = None
    crawl4ai_endpoint: str | None = None
    ai_openai_base_url: str | None = None
    ai_openai_api_key: str | None = None
    ai_openai_model: str | None = None
    ai_anthropic_base_url: str | None = None
    ai_anthropic_api_key: str | None = None
    ai_anthropic_model: str | None = None
    ai_gemini_base_url: str | None = None
    ai_gemini_api_key: str | None = None
    ai_gemini_model: str | None = None


class WebFetchBatchRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)


@router.get("/config")
def get_webfetch_config():
    return {
        "providers": ALL_PROVIDERS,
        "config": load_config(masked=True),
    }


@router.put("/config")
def update_webfetch_config(payload: WebFetchConfigUpdate):
    updates: dict[str, Any] = payload.model_dump(exclude_none=True)
    cfg = save_config(updates)
    log_event(
        "INFO",
        "web_fetch",
        f"Web Fetch config updated (priority={','.join(cfg['priority'])}, min_chars={cfg['min_chars']})",
        event_code="wf_config_updated",
        event_params={"priority": ",".join(cfg["priority"]), "min_chars": cfg["min_chars"]},
    )
    return {
        "ok": True,
        "config": cfg,
        "message_code": "wf_config_saved",
        "message_params": {},
    }


@router.post("/batch")
async def run_webfetch_batch(payload: WebFetchBatchRequest):
    raw_urls = [u.strip() for u in (payload.urls or []) if u and u.strip()]
    if not raw_urls:
        raise HTTPException(
            status_code=400,
            detail={"code": "wf_urls_required", "message": "Please provide at least one URL"},
        )
    if len(raw_urls) > 100:
        raise HTTPException(
            status_code=400,
            detail={"code": "wf_too_many_urls", "message": "Maximum 100 URLs per batch"},
        )
    return await batch_fetch_urls(raw_urls)
