"""Hybrid retrieval: SQLite BLOB vector cosine search + FTS5 BM25 merged with Reciprocal Rank Fusion (RRF)."""
from __future__ import annotations

import time
from typing import Any

from app.db import get_conn
from app.logging_util import log_event
from app.retrieval.chunking import build_fts_query
from app.retrieval.embeddings import (
    EmbeddingError,
    EmbeddingProvider,
    build_embedding_provider,
    dot_product,
    load_retrieval_config,
    normalize_vector,
    unpack_vector,
)


def _fts_search(
    query: str,
    *,
    platforms: list[str] | None,
    limit: int,
) -> list[tuple[int, float]]:
    """Run FTS5 BM25 query. Returns [(chunk_id, bm25_score)] ordered best-first."""
    match_expr = build_fts_query(query)
    if not match_expr:
        return []

    where = ["retrieval_chunks_fts MATCH ?"]
    params: list[Any] = [match_expr]
    if platforms:
        ph = ",".join("?" for _ in platforms)
        where.append(f"rc.platform IN ({ph})")
        params.extend(platforms)
    where.append("(c.deleted_at IS NULL OR c.deleted_at = '')")
    params.append(limit)

    sql = f"""
        SELECT rc.id AS chunk_id, bm25(retrieval_chunks_fts, 3.0, 2.0, 1.0) AS rank_score
        FROM retrieval_chunks_fts
        JOIN retrieval_chunks rc ON rc.id = CAST(retrieval_chunks_fts.chunk_id AS INTEGER)
        JOIN conversations c ON c.id = rc.conversation_id
        WHERE {' AND '.join(where)}
        ORDER BY rank_score ASC
        LIMIT ?
    """
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [(int(r["chunk_id"]), float(r["rank_score"])) for r in rows]


def _vector_search(
    query_vec: list[float],
    *,
    model_name: str,
    platforms: list[str] | None,
    limit: int,
) -> list[tuple[int, float]]:
    """Scan float32 BLOB embeddings for matching model/dim and compute dot product cosine similarity."""
    if not query_vec:
        return []
    q_norm = normalize_vector(query_vec)
    q_dim = len(q_norm)

    where = [
        "rc.embedding_status = 'embedded'",
        "rc.embedding IS NOT NULL",
        "rc.embedding_dim = ?",
        "(c.deleted_at IS NULL OR c.deleted_at = '')",
    ]
    params: list[Any] = [q_dim]
    if model_name:
        where.append("rc.embedding_model = ?")
        params.append(model_name)
    if platforms:
        ph = ",".join("?" for _ in platforms)
        where.append(f"rc.platform IN ({ph})")
        params.extend(platforms)

    sql = f"""
        SELECT rc.id AS chunk_id, rc.embedding AS embedding
        FROM retrieval_chunks rc
        JOIN conversations c ON c.id = rc.conversation_id
        WHERE {' AND '.join(where)}
    """
    scored: list[tuple[int, float]] = []
    with get_conn() as conn:
        cursor = conn.execute(sql, params)
        for row in cursor:
            blob = row["embedding"]
            if not blob:
                continue
            vec = unpack_vector(blob)
            if len(vec) != q_dim:
                continue
            score = dot_product(q_norm, vec)
            scored.append((int(row["chunk_id"]), float(score)))
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored[:limit]


def rrf_fuse(
    vector_hits: list[tuple[int, float]],
    fts_hits: list[tuple[int, float]],
    *,
    rrf_k: int = 60,
    vector_weight: float = 1.0,
    fts_weight: float = 1.0,
) -> list[dict[str, Any]]:
    """Merge ranked lists using Reciprocal Rank Fusion (RRF)."""
    merged: dict[int, dict[str, Any]] = {}

    for rank, (cid, score) in enumerate(vector_hits, start=1):
        entry = merged.setdefault(
            cid,
            {
                "chunk_id": cid,
                "rrf_score": 0.0,
                "vector_score": None,
                "vector_rank": None,
                "fts_score": None,
                "fts_rank": None,
            },
        )
        entry["vector_score"] = round(score, 6)
        entry["vector_rank"] = rank
        entry["rrf_score"] += vector_weight / (rrf_k + rank)

    for rank, (cid, bm25_val) in enumerate(fts_hits, start=1):
        entry = merged.setdefault(
            cid,
            {
                "chunk_id": cid,
                "rrf_score": 0.0,
                "vector_score": None,
                "vector_rank": None,
                "fts_score": None,
                "fts_rank": None,
            },
        )
        entry["fts_score"] = round(bm25_val, 6)
        entry["fts_rank"] = rank
        entry["rrf_score"] += fts_weight / (rrf_k + rank)

    items = list(merged.values())
    items.sort(key=lambda x: x["rrf_score"], reverse=True)
    for it in items:
        it["rrf_score"] = round(it["rrf_score"], 6)
    return items


def retrieve(
    query: str,
    *,
    top_k: int = 5,
    mode: str = "hybrid",
    platforms: list[str] | None = None,
    rrf_k: int = 60,
    provider: EmbeddingProvider | None = None,
) -> dict[str, Any]:
    """Retrieve top-k source-attributed chunks using hybrid (vector + FTS5 + RRF), fts, or vector mode."""
    t0 = time.perf_counter()
    q = (query or "").strip()
    safe_top_k = max(1, min(int(top_k or 5), 50))
    safe_rrf_k = max(1, min(int(rrf_k or 60), 200))
    mode_norm = (mode or "hybrid").strip().lower()
    if mode_norm not in ("hybrid", "fts", "vector"):
        mode_norm = "hybrid"

    clean_platforms = [p.strip().lower() for p in (platforms or []) if p and p.strip()]
    if not q:
        return {
            "query": "",
            "mode_requested": mode_norm,
            "mode_used": mode_norm,
            "degraded": False,
            "warning_code": "",
            "warning_message": "",
            "latency_ms": 0.0,
            "total": 0,
            "results": [],
        }

    candidate_k = max(safe_top_k * 5, 30)
    degraded = False
    warning_code = ""
    warning_message = ""
    mode_used = mode_norm
    vector_hits: list[tuple[int, float]] = []
    fts_hits: list[tuple[int, float]] = []

    if mode_norm in ("hybrid", "vector"):
        cfg = load_retrieval_config()
        try:
            eff_provider = provider or build_embedding_provider(cfg)
            q_vecs = eff_provider.embed_texts([q], task_type="RETRIEVAL_QUERY")
            if q_vecs:
                vector_hits = _vector_search(
                    q_vecs[0],
                    model_name=eff_provider.model_name,
                    platforms=clean_platforms or None,
                    limit=candidate_k,
                )
        except EmbeddingError as exc:
            if mode_norm == "vector":
                raise
            degraded = True
            mode_used = "fts"
            warning_code = exc.code
            warning_message = exc.message
            log_event(
                "WARNING",
                "retrieval",
                f"Hybrid query degraded to FTS-only ({exc.code}): {exc.message}",
                event_code="retrieval_query_degraded",
                event_params={"code": exc.code, "error": exc.message},
            )

    if mode_norm in ("hybrid", "fts"):
        fts_hits = _fts_search(q, platforms=clean_platforms or None, limit=candidate_k)

    fused = rrf_fuse(vector_hits, fts_hits, rrf_k=safe_rrf_k)[:safe_top_k]
    chunk_ids = [item["chunk_id"] for item in fused]
    meta_by_id: dict[int, dict[str, Any]] = {}
    if chunk_ids:
        ph = ",".join("?" for _ in chunk_ids)
        with get_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT id, conversation_id, platform, cid, title, file_path,
                       chunk_index, heading, source_url, content, char_count,
                       embedding_status, embedding_model
                FROM retrieval_chunks
                WHERE id IN ({ph})
                """,
                chunk_ids,
            ).fetchall()
            for r in rows:
                meta_by_id[int(r["id"])] = dict(r)

    results: list[dict[str, Any]] = []
    for item in fused:
        meta = meta_by_id.get(item["chunk_id"])
        if not meta:
            continue
        results.append(
            {
                "chunk_id": meta["id"],
                "conversation_id": meta["conversation_id"],
                "cid": meta["cid"],
                "platform": meta["platform"],
                "title": meta["title"],
                "file_path": meta["file_path"],
                "chunk_index": meta["chunk_index"],
                "heading": meta["heading"],
                "source_url": meta["source_url"],
                "content": meta["content"],
                "char_count": meta["char_count"],
                "score": item["rrf_score"],
                "rrf_score": item["rrf_score"],
                "vector_score": item["vector_score"],
                "vector_rank": item["vector_rank"],
                "fts_score": item["fts_score"],
                "fts_rank": item["fts_rank"],
                "embedding_status": meta["embedding_status"],
            }
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        "query": q,
        "mode_requested": mode_norm,
        "mode_used": mode_used,
        "degraded": degraded,
        "warning_code": warning_code,
        "warning_message": warning_message,
        "latency_ms": elapsed_ms,
        "total": len(results),
        "vector_hit_count": len(vector_hits),
        "fts_hit_count": len(fts_hits),
        "results": results,
    }
