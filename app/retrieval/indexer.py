"""Incremental chunk indexer with persistent job state, stop support, and completeness tracking."""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.db import get_conn, now_str
from app.logging_util import log_event
from app.retrieval.chunking import Chunk, chunk_document, tokenize_for_fts
from app.retrieval.embeddings import (
    EmbeddingError,
    EmbeddingProvider,
    build_embedding_provider,
    get_public_retrieval_config,
    load_retrieval_config,
    pack_vector,
)

_INDEX_LOCK = threading.Lock()
_ACTIVE_JOB_ID: str | None = None
_ACTIVE_THREAD: threading.Thread | None = None

_ACTIVE_STATUSES = ("running", "waiting")

DEFAULT_MAX_CONSECUTIVE_RATE_LIMITS = 5
DEFAULT_BACKOFF_BASE_SECONDS = 15.0
DEFAULT_BACKOFF_MAX_SECONDS = 120.0
MAX_RETRY_AFTER_SECONDS = 300.0
_STOP_POLL_STEP_SECONDS = 0.5


def compute_backoff_seconds(
    attempt: int,
    retry_after_seconds: float | None = None,
    *,
    base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS,
) -> float:
    """Compute wait duration for HTTP 429: honor Retry-After when present, else exponential backoff."""
    if retry_after_seconds is not None:
        return min(MAX_RETRY_AFTER_SECONDS, max(0.0, float(retry_after_seconds)))
    exp = base_seconds * (2 ** max(0, int(attempt) - 1))
    return min(max_seconds, max(0.0, float(exp)))


def _future_ts_str(seconds: float) -> str:
    target = datetime.now(timezone.utc) + timedelta(seconds=max(0.0, seconds))
    return target.strftime("%Y-%m-%d %H:%M:%S")


def _sleep_interruptible(
    seconds: float,
    job_id: str,
    sleeper: Callable[[float], None] | None,
) -> bool:
    """Sleep for `seconds` while checking stop_requested. Returns True if interrupted by stop."""
    if _is_stop_requested(job_id):
        return True
    if seconds <= 0:
        return False
    if sleeper is not None:
        sleeper(seconds)
        return _is_stop_requested(job_id)
    remaining = float(seconds)
    while remaining > 0:
        step = min(remaining, _STOP_POLL_STEP_SECONDS)
        time.sleep(step)
        remaining -= step
        if _is_stop_requested(job_id):
            return True
    return False


def _upsert_fts(conn: Any, chunk_id: int, title: str, heading: str, content: str) -> None:
    conn.execute("DELETE FROM retrieval_chunks_fts WHERE chunk_id = ?", (chunk_id,))
    conn.execute(
        "INSERT INTO retrieval_chunks_fts (chunk_id, title, heading, content) VALUES (?, ?, ?, ?)",
        (
            chunk_id,
            tokenize_for_fts(title),
            tokenize_for_fts(heading),
            tokenize_for_fts(content),
        ),
    )


def _delete_chunk_row(conn: Any, chunk_id: int) -> None:
    conn.execute("DELETE FROM retrieval_chunks_fts WHERE chunk_id = ?", (chunk_id,))
    conn.execute("DELETE FROM retrieval_chunks WHERE id = ?", (chunk_id,))


def purge_deleted_documents() -> int:
    """Delete chunks whose parent conversation is soft-deleted or no longer exists."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT rc.id, rc.conversation_id
            FROM retrieval_chunks rc
            LEFT JOIN conversations c ON c.id = rc.conversation_id
            WHERE c.id IS NULL OR (c.deleted_at IS NOT NULL AND c.deleted_at != '')
            """
        ).fetchall()
        if not rows:
            return 0
        deleted_docs = len({int(r["conversation_id"]) for r in rows})
        for r in rows:
            _delete_chunk_row(conn, int(r["id"]))
        return deleted_docs


def _sync_doc_chunks(
    conn: Any,
    chunks: list[Chunk],
    conversation_id: int,
    *,
    model_name: str,
    output_dim: int | None,
    force_reembed: bool,
) -> tuple[list[int], int]:
    """Upsert document chunks into SQLite and FTS5. Returns (chunk_ids_needing_embedding, reused_count)."""
    existing_rows = conn.execute(
        """
        SELECT id, chunk_index, content_hash, embedding, embedding_model, embedding_dim, embedding_status
        FROM retrieval_chunks
        WHERE conversation_id = ?
        """,
        (conversation_id,),
    ).fetchall()

    existing_by_idx = {int(r["chunk_index"]): dict(r) for r in existing_rows}
    # Index reusable embeddings by content_hash so shifted chunk indices still skip re-embedding.
    reusable_by_hash: dict[str, dict[str, Any]] = {}
    for r in existing_rows:
        if (
            not force_reembed
            and r["embedding"] is not None
            and r["embedding_status"] == "embedded"
            and r["embedding_model"] == model_name
            and (not output_dim or int(r["embedding_dim"]) == int(output_dim))
        ):
            reusable_by_hash[str(r["content_hash"])] = dict(r)

    new_indices = {c.chunk_index for c in chunks}
    for old_idx, old_row in existing_by_idx.items():
        if old_idx not in new_indices:
            _delete_chunk_row(conn, int(old_row["id"]))

    to_embed_ids: list[int] = []
    reused = 0
    ts = now_str()

    for ch in chunks:
        old = existing_by_idx.get(ch.chunk_index)
        reused_src = reusable_by_hash.get(ch.content_hash)

        if old:
            chunk_id = int(old["id"])
            same_hash = old["content_hash"] == ch.content_hash
            already_valid = (
                not force_reembed
                and same_hash
                and old["embedding"] is not None
                and old["embedding_status"] == "embedded"
                and old["embedding_model"] == model_name
                and (not output_dim or int(old["embedding_dim"]) == int(output_dim))
            )
            if already_valid:
                conn.execute(
                    """
                    UPDATE retrieval_chunks
                    SET platform = ?, cid = ?, title = ?, file_path = ?, heading = ?,
                        source_url = ?, content = ?, char_count = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        ch.platform,
                        ch.cid,
                        ch.title,
                        ch.file_path,
                        ch.heading,
                        ch.source_url,
                        ch.content,
                        ch.char_count,
                        ts,
                        chunk_id,
                    ),
                )
                _upsert_fts(conn, chunk_id, ch.title, ch.heading, ch.content)
                reused += 1
            elif reused_src is not None:
                conn.execute(
                    """
                    UPDATE retrieval_chunks
                    SET platform = ?, cid = ?, title = ?, file_path = ?, heading = ?,
                        source_url = ?, content = ?, content_hash = ?, char_count = ?,
                        embedding = ?, embedding_model = ?, embedding_dim = ?,
                        embedding_status = 'embedded', embedding_error = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        ch.platform,
                        ch.cid,
                        ch.title,
                        ch.file_path,
                        ch.heading,
                        ch.source_url,
                        ch.content,
                        ch.content_hash,
                        ch.char_count,
                        reused_src["embedding"],
                        reused_src["embedding_model"],
                        int(reused_src["embedding_dim"]),
                        ts,
                        chunk_id,
                    ),
                )
                _upsert_fts(conn, chunk_id, ch.title, ch.heading, ch.content)
                reused += 1
            else:
                conn.execute(
                    """
                    UPDATE retrieval_chunks
                    SET platform = ?, cid = ?, title = ?, file_path = ?, heading = ?,
                        source_url = ?, content = ?, content_hash = ?, char_count = ?,
                        embedding = NULL, embedding_model = '', embedding_dim = 0,
                        embedding_status = 'pending', embedding_error = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        ch.platform,
                        ch.cid,
                        ch.title,
                        ch.file_path,
                        ch.heading,
                        ch.source_url,
                        ch.content,
                        ch.content_hash,
                        ch.char_count,
                        ts,
                        chunk_id,
                    ),
                )
                _upsert_fts(conn, chunk_id, ch.title, ch.heading, ch.content)
                to_embed_ids.append(chunk_id)
        else:
            if reused_src is not None:
                cur = conn.execute(
                    """
                    INSERT INTO retrieval_chunks (
                        conversation_id, platform, cid, title, file_path, chunk_index,
                        heading, source_url, content, content_hash, char_count,
                        embedding, embedding_model, embedding_dim, embedding_status,
                        embedding_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'embedded', '', ?)
                    """,
                    (
                        ch.conversation_id,
                        ch.platform,
                        ch.cid,
                        ch.title,
                        ch.file_path,
                        ch.chunk_index,
                        ch.heading,
                        ch.source_url,
                        ch.content,
                        ch.content_hash,
                        ch.char_count,
                        reused_src["embedding"],
                        reused_src["embedding_model"],
                        int(reused_src["embedding_dim"]),
                        ts,
                    ),
                )
                chunk_id = int(cur.lastrowid)
                _upsert_fts(conn, chunk_id, ch.title, ch.heading, ch.content)
                reused += 1
            else:
                cur = conn.execute(
                    """
                    INSERT INTO retrieval_chunks (
                        conversation_id, platform, cid, title, file_path, chunk_index,
                        heading, source_url, content, content_hash, char_count,
                        embedding, embedding_model, embedding_dim, embedding_status,
                        embedding_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '', 0, 'pending', '', ?)
                    """,
                    (
                        ch.conversation_id,
                        ch.platform,
                        ch.cid,
                        ch.title,
                        ch.file_path,
                        ch.chunk_index,
                        ch.heading,
                        ch.source_url,
                        ch.content,
                        ch.content_hash,
                        ch.char_count,
                        ts,
                    ),
                )
                chunk_id = int(cur.lastrowid)
                _upsert_fts(conn, chunk_id, ch.title, ch.heading, ch.content)
                to_embed_ids.append(chunk_id)

    return to_embed_ids, reused


def _create_job(mode: str, force_reembed: bool, provider: str, model: str) -> str:
    job_id = uuid.uuid4().hex[:12]
    ts = now_str()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO retrieval_index_jobs (
                id, mode, force_reembed, status, provider, model, started_at, updated_at
            ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?)
            """,
            (job_id, mode, 1 if force_reembed else 0, provider, model, ts, ts),
        )
    return job_id


def _update_job(job_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now_str()
    cols = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [job_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE retrieval_index_jobs SET {cols} WHERE id = ?", vals)


def _is_stop_requested(job_id: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT stop_requested FROM retrieval_index_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        return bool(row and row["stop_requested"])


def _count_pending_chunks() -> int:
    with get_conn() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM retrieval_chunks WHERE embedding_status != 'embedded'"
            ).fetchone()[0]
        )


def _mark_chunks_failed(chunk_rows: list[dict[str, Any]], err_label: str) -> None:
    ts = now_str()
    with get_conn() as conn:
        for r in chunk_rows:
            conn.execute(
                """
                UPDATE retrieval_chunks
                SET embedding_status = 'failed', embedding_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (err_label, ts, int(r["id"])),
            )


def _embed_chunk_batch_once(
    provider: EmbeddingProvider,
    chunk_rows: list[dict[str, Any]],
) -> tuple[bool, int, str, str, float | None]:
    """Attempt one embedding call. Returns (ok, embedded_count, err_code, err_msg, retry_after_seconds)."""
    if not chunk_rows:
        return True, 0, "", "", None
    texts = [
        "\n".join(p for p in (r["title"], r["heading"], r["content"]) if p).strip()
        for r in chunk_rows
    ]
    ts = now_str()
    try:
        vectors = provider.embed_texts(texts, task_type="RETRIEVAL_DOCUMENT")
    except EmbeddingError as exc:
        return False, 0, exc.code, exc.message, exc.retry_after_seconds
    except Exception as exc:
        return False, 0, "retrieval_embed_error", str(exc)[:240], None

    with get_conn() as conn:
        for r, vec in zip(chunk_rows, vectors):
            blob = pack_vector(vec, normalize=True)
            conn.execute(
                """
                UPDATE retrieval_chunks
                SET embedding = ?, embedding_model = ?, embedding_dim = ?,
                    embedding_status = 'embedded', embedding_error = '', updated_at = ?
                WHERE id = ?
                """,
                (blob, provider.model_name, len(vec), ts, int(r["id"])),
            )
    return True, len(chunk_rows), "", "", None


def _embed_chunk_batch(
    provider: EmbeddingProvider,
    chunk_rows: list[dict[str, Any]],
) -> tuple[int, int, str, str]:
    """Embed a batch of chunk rows without retry. Returns (embedded_count, failed_count, err_code, err_msg)."""
    ok, emb_count, ecode, emsg, _ = _embed_chunk_batch_once(provider, chunk_rows)
    if ok:
        return emb_count, 0, "", ""
    _mark_chunks_failed(chunk_rows, f"{ecode}: {emsg}")
    if ecode != "retrieval_embed_error":
        log_event(
            "WARNING",
            "retrieval",
            f"Embedding batch failed ({ecode}): {emsg}",
            event_code="retrieval_embed_failed",
            event_params={
                "provider": provider.provider_name,
                "model": provider.model_name,
                "code": ecode,
                "error": emsg,
            },
        )
    return 0, len(chunk_rows), ecode, emsg


def run_index_job(
    *,
    mode: str = "incremental",
    force_reembed: bool = False,
    provider: EmbeddingProvider | None = None,
    job_id: str | None = None,
    platforms: list[str] | None = None,
    sleeper: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    min_batch_interval_seconds: float | None = None,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_RATE_LIMITS,
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS,
) -> dict[str, Any]:
    """Execute an indexing job synchronously (used by background thread and unit tests)."""
    cfg = load_retrieval_config()
    eff_provider = provider or build_embedding_provider(cfg)
    eff_interval = (
        cfg.min_batch_interval_seconds
        if min_batch_interval_seconds is None
        else max(0.0, float(min_batch_interval_seconds))
    )
    eff_max_failures = max(1, int(max_consecutive_failures))
    now_fn = clock or time.monotonic
    mode_norm = "full" if mode == "full" else "incremental"
    jid = job_id or _create_job(mode_norm, force_reembed, eff_provider.provider_name, eff_provider.model_name)

    log_event(
        "INFO",
        "retrieval",
        f"Retrieval index job started: {jid} (mode={mode_norm}, batch_size={cfg.batch_size}, min_interval={eff_interval:.1f}s)",
        event_code="retrieval_index_started",
        event_params={
            "job_id": jid,
            "mode": mode_norm,
            "force": force_reembed,
            "batch_size": cfg.batch_size,
            "min_interval_seconds": eff_interval,
        },
    )

    deleted_docs = purge_deleted_documents()

    with get_conn() as conn:
        if platforms:
            ph = ",".join("?" for _ in platforms)
            docs = conn.execute(
                f"""
                SELECT id, platform, cid, title, file_path, extra_meta
                FROM conversations
                WHERE (deleted_at IS NULL OR deleted_at = '') AND platform IN ({ph})
                ORDER BY id ASC
                """,
                platforms,
            ).fetchall()
        else:
            docs = conn.execute(
                """
                SELECT id, platform, cid, title, file_path, extra_meta
                FROM conversations
                WHERE (deleted_at IS NULL OR deleted_at = '')
                ORDER BY id ASC
                """
            ).fetchall()

    total_docs = len(docs)
    _update_job(jid, total_docs=total_docs, deleted_docs=deleted_docs)

    processed_docs = 0
    total_chunks = 0
    embedded_chunks = 0
    skipped_chunks = 0
    failed_chunks = 0
    pending_embed_ids: list[int] = []
    last_err_code = ""
    last_err_msg = ""
    stopped = False
    fatal_api_error = False
    fatal_rate_limit = False
    consecutive_failures = 0
    last_request_ts: float | None = None

    def flush_batch(batch_ids: list[int]) -> None:
        nonlocal embedded_chunks, failed_chunks, last_err_code, last_err_msg
        nonlocal fatal_api_error, fatal_rate_limit, stopped, consecutive_failures, last_request_ts
        if not batch_ids:
            return
        with get_conn() as conn:
            ph = ",".join("?" for _ in batch_ids)
            rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT id, title, heading, content FROM retrieval_chunks WHERE id IN ({ph}) ORDER BY id ASC",
                    batch_ids,
                ).fetchall()
            ]
        if not rows:
            return

        # 批次间最小间隔节流，适配免费层 TPM/RPM
        if last_request_ts is not None and eff_interval > 0:
            wait_needed = eff_interval - (now_fn() - last_request_ts)
            if wait_needed > 0:
                if _sleep_interruptible(wait_needed, jid, sleeper):
                    stopped = True
                    return

        while True:
            if _is_stop_requested(jid):
                stopped = True
                return

            ok, emb_count, ecode, emsg, retry_after_sec = _embed_chunk_batch_once(eff_provider, rows)
            last_request_ts = now_fn()

            if ok:
                embedded_chunks += emb_count
                if consecutive_failures > 0:
                    consecutive_failures = 0
                    last_err_code = ""
                    last_err_msg = ""
                    _update_job(
                        jid,
                        status="running",
                        consecutive_failures=0,
                        retry_after_at="",
                        error_code="",
                        error_message="",
                    )
                return

            if ecode == "retrieval_rate_limited":
                consecutive_failures += 1
                if consecutive_failures >= eff_max_failures:
                    abort_msg = (
                        f"Rate limit (HTTP 429) hit {consecutive_failures} consecutive times; "
                        f"job aborted (threshold={eff_max_failures})"
                    )
                    _mark_chunks_failed(rows, f"retrieval_rate_limited: {emsg}")
                    failed_chunks += len(rows)
                    fatal_rate_limit = True
                    last_err_code = "retrieval_rate_limit_aborted"
                    last_err_msg = abort_msg
                    _update_job(
                        jid,
                        consecutive_failures=consecutive_failures,
                        retry_after_at="",
                        failed_chunks=failed_chunks,
                        error_code=last_err_code,
                        error_message=last_err_msg,
                    )
                    log_event(
                        "WARNING",
                        "retrieval",
                        abort_msg,
                        event_code="retrieval_rate_limit_aborted",
                        event_params={
                            "job_id": jid,
                            "provider": eff_provider.provider_name,
                            "model": eff_provider.model_name,
                            "attempts": consecutive_failures,
                            "threshold": eff_max_failures,
                            "failed_batch_size": len(rows),
                        },
                    )
                    return

                wait_sec = compute_backoff_seconds(
                    consecutive_failures,
                    retry_after_sec,
                    base_seconds=backoff_base_seconds,
                    max_seconds=backoff_max_seconds,
                )
                retry_at = _future_ts_str(wait_sec)
                wait_msg = (
                    f"Rate limit (HTTP 429); waiting {wait_sec:.0f}s before retry "
                    f"({consecutive_failures}/{eff_max_failures})"
                )
                last_err_code = "retrieval_rate_limited"
                last_err_msg = wait_msg
                _update_job(
                    jid,
                    status="waiting",
                    consecutive_failures=consecutive_failures,
                    retry_after_at=retry_at,
                    error_code=last_err_code,
                    error_message=last_err_msg,
                )
                log_event(
                    "WARNING",
                    "retrieval",
                    wait_msg,
                    event_code="retrieval_rate_limited",
                    event_params={
                        "job_id": jid,
                        "provider": eff_provider.provider_name,
                        "model": eff_provider.model_name,
                        "attempt": consecutive_failures,
                        "max_attempts": eff_max_failures,
                        "wait_seconds": round(wait_sec, 2),
                        "retry_after_header": retry_after_sec,
                    },
                )
                if _sleep_interruptible(wait_sec, jid, sleeper):
                    stopped = True
                    return
                continue

            # 非 429 错误：直接标记失败并退出当前批次重试
            _mark_chunks_failed(rows, f"{ecode}: {emsg}")
            failed_chunks += len(rows)
            last_err_code = ecode
            last_err_msg = emsg
            if ecode != "retrieval_embed_error":
                log_event(
                    "WARNING",
                    "retrieval",
                    f"Embedding batch failed ({ecode}): {emsg}",
                    event_code="retrieval_embed_failed",
                    event_params={
                        "provider": eff_provider.provider_name,
                        "model": eff_provider.model_name,
                        "code": ecode,
                        "error": emsg,
                    },
                )
            if ecode in ("retrieval_no_api_key", "retrieval_invalid_api_key"):
                fatal_api_error = True
            return

    batch_size = cfg.batch_size
    for doc in docs:
        if _is_stop_requested(jid):
            stopped = True
            break

        conv_id = int(doc["id"])
        fp = (doc["file_path"] or "").strip()
        title = doc["title"] or ""
        platform = doc["platform"] or "gemini"
        cid = doc["cid"] or ""
        _update_job(jid, current_doc=title or fp or cid)

        extra_meta: dict[str, Any] = {}
        raw_meta = doc["extra_meta"] or ""
        if raw_meta:
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict):
                    extra_meta = parsed
            except Exception:
                extra_meta = {}

        if not fp:
            processed_docs += 1
            continue
        path = Path(fp)
        if not path.exists() or not path.is_file():
            with get_conn() as conn:
                old_rows = conn.execute(
                    "SELECT id FROM retrieval_chunks WHERE conversation_id = ?",
                    (conv_id,),
                ).fetchall()
                for orow in old_rows:
                    _delete_chunk_row(conn, int(orow["id"]))
            processed_docs += 1
            continue

        try:
            md_text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            processed_docs += 1
            continue

        chunks = chunk_document(
            conversation_id=conv_id,
            platform=platform,
            cid=cid,
            title=title,
            file_path=fp,
            markdown_text=md_text,
            extra_meta=extra_meta,
        )
        total_chunks += len(chunks)

        with get_conn() as conn:
            need_ids, reused = _sync_doc_chunks(
                conn,
                chunks,
                conv_id,
                model_name=eff_provider.model_name,
                output_dim=eff_provider.output_dim,
                force_reembed=(force_reembed and mode_norm == "full"),
            )
        skipped_chunks += reused
        if not fatal_api_error and not fatal_rate_limit:
            pending_embed_ids.extend(need_ids)
            while len(pending_embed_ids) >= batch_size:
                if _is_stop_requested(jid):
                    stopped = True
                    break
                chunk_slice = pending_embed_ids[:batch_size]
                pending_embed_ids = pending_embed_ids[batch_size:]
                flush_batch(chunk_slice)
                if fatal_api_error or fatal_rate_limit or stopped:
                    break
        else:
            failed_chunks += len(need_ids)

        processed_docs += 1
        _update_job(
            jid,
            processed_docs=processed_docs,
            total_chunks=total_chunks,
            embedded_chunks=embedded_chunks,
            skipped_chunks=skipped_chunks,
            failed_chunks=failed_chunks,
            pending_chunks=_count_pending_chunks(),
            consecutive_failures=consecutive_failures,
            error_code=last_err_code,
            error_message=last_err_msg,
        )
        if stopped or fatal_rate_limit:
            break

    if not stopped and not fatal_api_error and not fatal_rate_limit and pending_embed_ids:
        flush_batch(pending_embed_ids)
        pending_embed_ids = []

    pending_total = _count_pending_chunks()
    if stopped:
        final_status = "stopped"
    elif fatal_rate_limit:
        final_status = "failed"
    elif fatal_api_error and embedded_chunks == 0:
        final_status = "failed"
    elif failed_chunks > 0:
        final_status = "partial"
    else:
        final_status = "completed"

    finished_at = now_str()
    _update_job(
        jid,
        status=final_status,
        processed_docs=processed_docs,
        deleted_docs=deleted_docs,
        total_chunks=total_chunks,
        embedded_chunks=embedded_chunks,
        skipped_chunks=skipped_chunks,
        failed_chunks=failed_chunks,
        pending_chunks=pending_total,
        consecutive_failures=consecutive_failures,
        retry_after_at="",
        current_doc="",
        error_code=last_err_code,
        error_message=last_err_msg,
        finished_at=finished_at,
    )

    if stopped:
        log_event(
            "INFO",
            "retrieval",
            f"Retrieval index job stopped: {jid}",
            event_code="retrieval_index_stopped",
            event_params={"job_id": jid, "processed_docs": processed_docs, "total_docs": total_docs},
        )
    else:
        log_event(
            "INFO" if final_status == "completed" else "WARNING",
            "retrieval",
            f"Retrieval index job finished: {jid} ({final_status})",
            event_code="retrieval_index_finished",
            event_params={
                "job_id": jid,
                "status": final_status,
                "docs": processed_docs,
                "embedded": embedded_chunks,
                "skipped": skipped_chunks,
                "failed": failed_chunks,
                "deleted_docs": deleted_docs,
            },
        )

    return get_job(jid) or {"id": jid, "status": final_status}


def start_index_job(*, mode: str = "incremental", force_reembed: bool = False) -> dict[str, Any]:
    """Launch an indexing job in a daemon thread (idempotent, single active job)."""
    global _ACTIVE_JOB_ID, _ACTIVE_THREAD
    with _INDEX_LOCK:
        if _ACTIVE_THREAD is not None and _ACTIVE_THREAD.is_alive() and _ACTIVE_JOB_ID:
            cur = get_job(_ACTIVE_JOB_ID)
            if cur and cur.get("status") in _ACTIVE_STATUSES:
                return {"already_running": True, "job": cur}

        cfg = load_retrieval_config()
        if not cfg.api_key:
            raise EmbeddingError(
                "retrieval_no_api_key",
                "Gemini embedding API key is not configured",
                status_code=400,
            )

        mode_norm = "full" if mode == "full" else "incremental"
        jid = _create_job(mode_norm, force_reembed, cfg.provider, cfg.model)
        _ACTIVE_JOB_ID = jid

        def _worker() -> None:
            global _ACTIVE_JOB_ID
            try:
                run_index_job(mode=mode_norm, force_reembed=force_reembed, job_id=jid)
            except Exception as exc:
                _update_job(
                    jid,
                    status="failed",
                    error_code="retrieval_index_crash",
                    error_message=str(exc)[:240],
                    finished_at=now_str(),
                )
            finally:
                with _INDEX_LOCK:
                    if _ACTIVE_JOB_ID == jid:
                        _ACTIVE_JOB_ID = None

        t = threading.Thread(target=_worker, name=f"retrieval-index-{jid}", daemon=True)
        _ACTIVE_THREAD = t
        t.start()

    return {"already_running": False, "job": get_job(jid)}


def request_stop_index_job() -> dict[str, Any]:
    """Signal the active job to stop cleanly after the current batch."""
    with _INDEX_LOCK:
        active_id = _ACTIVE_JOB_ID
    if not active_id:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM retrieval_index_jobs WHERE status IN ('running', 'waiting') ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            if row:
                active_id = str(row["id"])
    if not active_id:
        return {"ok": False, "code": "retrieval_no_active_job"}

    _update_job(active_id, stop_requested=1)
    log_event(
        "INFO",
        "retrieval",
        f"Retrieval index stop requested: {active_id}",
        event_code="retrieval_index_stop_requested",
        event_params={"job_id": active_id},
    )
    return {"ok": True, "job_id": active_id, "job": get_job(active_id)}


def get_job(job_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM retrieval_index_jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None


def list_jobs(limit: int = 10) -> list[dict[str, Any]]:
    safe_limit = max(1, min(limit, 50))
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM retrieval_index_jobs ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_retrieval_status() -> dict[str, Any]:
    """Return index completeness counts, per-platform breakdown, active/latest job, and masked config."""
    with get_conn() as conn:
        total_docs = int(
            conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE (deleted_at IS NULL OR deleted_at = '')"
            ).fetchone()[0]
        )
        indexed_docs = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT rc.conversation_id)
                FROM retrieval_chunks rc
                JOIN conversations c ON c.id = rc.conversation_id
                WHERE (c.deleted_at IS NULL OR c.deleted_at = '')
                """
            ).fetchone()[0]
        )
        total_chunks = int(conn.execute("SELECT COUNT(*) FROM retrieval_chunks").fetchone()[0])
        embedded_chunks = int(
            conn.execute(
                "SELECT COUNT(*) FROM retrieval_chunks WHERE embedding_status = 'embedded' AND embedding IS NOT NULL"
            ).fetchone()[0]
        )
        pending_chunks = int(
            conn.execute(
                "SELECT COUNT(*) FROM retrieval_chunks WHERE embedding_status = 'pending'"
            ).fetchone()[0]
        )
        failed_chunks = int(
            conn.execute(
                "SELECT COUNT(*) FROM retrieval_chunks WHERE embedding_status = 'failed'"
            ).fetchone()[0]
        )
        by_platform_rows = conn.execute(
            """
            SELECT platform,
                   COUNT(*) AS total_chunks,
                   SUM(CASE WHEN embedding_status = 'embedded' AND embedding IS NOT NULL THEN 1 ELSE 0 END) AS embedded_chunks,
                   SUM(CASE WHEN embedding_status = 'pending' THEN 1 ELSE 0 END) AS pending_chunks,
                   SUM(CASE WHEN embedding_status = 'failed' THEN 1 ELSE 0 END) AS failed_chunks
            FROM retrieval_chunks
            GROUP BY platform
            ORDER BY total_chunks DESC
            """
        ).fetchall()

    jobs = list_jobs(limit=5)
    active_job = next((j for j in jobs if j.get("status") in _ACTIVE_STATUSES), None)
    latest_job = jobs[0] if jobs else None
    is_complete = (
        total_docs == indexed_docs
        and pending_chunks == 0
        and failed_chunks == 0
        and (total_docs == 0 or embedded_chunks > 0)
    )
    config = get_public_retrieval_config()
    return {
        "total_docs": total_docs,
        "indexed_docs": indexed_docs,
        "total_chunks": total_chunks,
        "embedded_chunks": embedded_chunks,
        "pending_chunks": pending_chunks,
        "failed_chunks": failed_chunks,
        "is_complete": is_complete,
        "by_platform": [dict(r) for r in by_platform_rows],
        "active_job": active_job,
        "latest_job": latest_job,
        "config": config,
    }
