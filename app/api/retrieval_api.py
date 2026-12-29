"""Thin retrieval layer API: provider config, incremental indexing jobs, and hybrid RRF search."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.logging_util import log_event
from app.retrieval.embeddings import (
    EmbeddingError,
    build_embedding_provider,
    clear_retrieval_api_key,
    get_public_retrieval_config,
    load_retrieval_config,
    save_retrieval_config,
)
from app.retrieval.indexer import (
    get_retrieval_status,
    list_jobs,
    request_stop_index_job,
    start_index_job,
)
from app.retrieval.search import retrieve

router = APIRouter(prefix="/api/retrieval", tags=["retrieval"])


class RetrievalConfigUpdate(BaseModel):
    provider: str | None = None
    model: str | None = None
    output_dim: int | None = None
    base_url: str | None = None
    batch_size: int | None = None
    min_batch_interval_seconds: float | None = None
    api_key: str | None = None


class RetrievalIndexStartRequest(BaseModel):
    mode: str = "incremental"
    force_reembed: bool = False


class RetrievalQueryRequest(BaseModel):
    query: str
    top_k: int = 5
    mode: str = "hybrid"
    platforms: list[str] = Field(default_factory=list)
    rrf_k: int = 60


def _err(code: str, message: str = "") -> dict[str, Any]:
    return {"code": code, "message": message or code, "params": {}}


@router.get("/status")
def api_retrieval_status():
    return get_retrieval_status()


@router.get("/config")
def api_retrieval_get_config():
    return get_public_retrieval_config()


@router.put("/config")
def api_retrieval_update_config(payload: RetrievalConfigUpdate):
    try:
        cfg = save_retrieval_config(payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(str(exc))) from exc
    log_event(
        "INFO",
        "retrieval",
        f"Updated retrieval config: provider={cfg['provider']} model={cfg['model']}",
        event_code="retrieval_config_updated",
        event_params={
            "provider": cfg["provider"],
            "model": cfg["model"],
            "dim": cfg["output_dim"],
            "has_key": cfg["has_api_key"],
        },
    )
    return {"ok": True, "config": cfg}


@router.delete("/config/api-key")
def api_retrieval_clear_api_key():
    cfg = clear_retrieval_api_key()
    log_event(
        "INFO",
        "retrieval",
        "Cleared retrieval API key",
        event_code="retrieval_api_key_cleared",
        event_params={"provider": cfg["provider"]},
    )
    return {"ok": True, "config": cfg}


@router.post("/config/test")
def api_retrieval_test_config():
    cfg = load_retrieval_config()
    try:
        provider = build_embedding_provider(cfg)
        vecs = provider.embed_texts(["retrieval layer connectivity check"], task_type="RETRIEVAL_QUERY")
        dim = len(vecs[0]) if vecs else 0
    except EmbeddingError as exc:
        log_event(
            "WARNING",
            "retrieval",
            f"Retrieval probe failed ({exc.code}): {exc.message}",
            event_code="retrieval_test_failed",
            event_params={
                "provider": cfg.provider,
                "model": cfg.model,
                "code": exc.code,
                "error": exc.message,
            },
        )
        raise HTTPException(status_code=400, detail=_err(exc.code, exc.message)) from exc
    log_event(
        "INFO",
        "retrieval",
        f"Retrieval probe succeeded (dim={dim})",
        event_code="retrieval_test_ok",
        event_params={"provider": cfg.provider, "model": cfg.model, "dim": dim},
    )
    return {"ok": True, "provider": cfg.provider, "model": cfg.model, "dim": dim}


@router.post("/index/start")
def api_retrieval_index_start(payload: RetrievalIndexStartRequest):
    try:
        result = start_index_job(mode=payload.mode, force_reembed=payload.force_reembed)
    except EmbeddingError as exc:
        raise HTTPException(status_code=400, detail=_err(exc.code, exc.message)) from exc
    return {"ok": True, **result}


@router.post("/index/stop")
def api_retrieval_index_stop():
    return request_stop_index_job()


@router.get("/index/jobs")
def api_retrieval_index_jobs(limit: int = 10):
    return {"items": list_jobs(limit=limit)}


@router.post("/query")
def api_retrieval_query(payload: RetrievalQueryRequest):
    try:
        return retrieve(
            payload.query,
            top_k=payload.top_k,
            mode=payload.mode,
            platforms=payload.platforms,
            rrf_k=payload.rrf_k,
        )
    except EmbeddingError as exc:
        raise HTTPException(status_code=400, detail=_err(exc.code, exc.message)) from exc
