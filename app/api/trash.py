"""会话三层删除管理 API：单条软删、批量删除、危险区全量删除、回收站与防拉回名单"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.db import get_conn, now_str
from app.logging_util import log_event
from app.platforms import is_valid_platform
from app.platforms.files_ingest import collect_hashes_for_conversations, recalculate_and_gc_originals

router = APIRouter(tags=["trash"])


class BatchDeleteRequest(BaseModel):
    ids: list[int] = Field(..., min_length=1)
    permanent: bool = False


class ScopePurgePreviewRequest(BaseModel):
    scope: str = Field(..., pattern="^(platform|account)$")
    platform: str | None = None
    account_id: int | None = None


class ScopePurgeRequest(ScopePurgePreviewRequest):
    confirm_text: str = Field(..., min_length=1)
    add_to_blocklist: bool = True


def _add_blocklist(conn: Any, platform: str, account_id: int, cid: str, title: str, ts: str) -> None:
    conn.execute(
        """
        INSERT INTO deleted_blocklist (platform, account_id, cid, title, deleted_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(platform, account_id, cid) DO UPDATE SET
            title = excluded.title,
            deleted_at = excluded.deleted_at
        """,
        (platform or "gemini", account_id, cid, title or "", ts),
    )


def _delete_disk_file(file_path: str | None) -> None:
    if not file_path:
        return
    try:
        Path(file_path).unlink(missing_ok=True)
    except OSError:
        pass


@router.delete("/api/conversations/{conv_id}")
def soft_delete_conversation(conv_id: int):
    """第 1 层：单条软删至回收站，并加入删除名单防同步拉回"""
    ts = now_str()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="会话不存在")
        plat = row["platform"] if "platform" in row.keys() and row["platform"] else "gemini"
        conn.execute("UPDATE conversations SET deleted_at = ? WHERE id = ?", (ts, conv_id))
        _add_blocklist(conn, plat, row["account_id"], row["cid"], row["title"], ts)
    log_event("INFO", "trash", f"单条软删会话 [{plat}] {row['title']} ({row['cid']})", event_code="trash_soft_deleted", event_params={"platform": plat, "title": row["title"], "cid": row["cid"]})
    return {"ok": True, "id": conv_id, "deleted_at": ts}


@router.post("/api/conversations/batch-delete")
def batch_delete_conversations(payload: BatchDeleteRequest):
    """第 2 层：多选批量删除（默认软删至回收站，可选彻底删除；均加入防拉回名单）"""
    unique_ids = sorted({int(i) for i in payload.ids if int(i) > 0})
    if not unique_ids:
        raise HTTPException(status_code=400, detail="请选择至少一条会话")

    ts = now_str()
    placeholders = ",".join("?" for _ in unique_ids)
    file_paths: list[str] = []
    affected_file_hashes: set[str] = set()
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, platform, account_id, cid, title, file_path FROM conversations WHERE id IN ({placeholders})",
            unique_ids,
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="未找到匹配会话")
        file_conv_ids = [int(r["id"]) for r in rows if (r["platform"] or "") == "files"]
        if payload.permanent and file_conv_ids:
            affected_file_hashes = collect_hashes_for_conversations(file_conv_ids)
        for r in rows:
            plat = r["platform"] or "gemini"
            _add_blocklist(conn, plat, r["account_id"], r["cid"], r["title"], ts)
            if payload.permanent and r["file_path"]:
                file_paths.append(r["file_path"])
        if payload.permanent:
            conn.execute(f"DELETE FROM conversations WHERE id IN ({placeholders})", unique_ids)
        else:
            conn.execute(
                f"UPDATE conversations SET deleted_at = ? WHERE id IN ({placeholders})",
                [ts, *unique_ids],
            )
    for fp in file_paths:
        _delete_disk_file(fp)
    if affected_file_hashes:
        recalculate_and_gc_originals(affected_file_hashes)
    log_event("INFO", "trash", f"批量删除 {len(rows)} 条会话 (permanent={payload.permanent})", event_code="trash_batch_deleted", event_params={"count": len(rows), "permanent": payload.permanent})
    return {"ok": True, "deleted_count": len(rows), "permanent": payload.permanent}


@router.get("/api/trash")
def list_trash(platform: str | None = None, limit: int = 200):
    safe_limit = max(1, min(limit, 500))
    where = ["(c.deleted_at IS NOT NULL AND c.deleted_at != '')"]
    params: list = []
    if is_valid_platform(platform):
        where.append("c.platform = ?")
        params.append(platform)
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT c.id, c.platform, c.account_id, a.name AS account_name, c.cid, c.title,
                   c.conv_date, c.turn_count, c.deleted_at
            FROM conversations c
            LEFT JOIN accounts a ON a.id = c.account_id
            WHERE {' AND '.join(where)}
            ORDER BY c.deleted_at DESC, c.id DESC
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) FROM conversations c WHERE {' AND '.join(where)}",
            params,
        ).fetchone()[0]
    return {"total": total, "items": [dict(r) for r in rows]}


@router.post("/api/trash/{conv_id}/restore")
def restore_conversation(conv_id: int):
    """从回收站恢复单条会话，并同步撤销其防拉回名单"""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="回收站中未找到该会话")
        plat = row["platform"] if "platform" in row.keys() and row["platform"] else "gemini"
        conn.execute("UPDATE conversations SET deleted_at = '' WHERE id = ?", (conv_id,))
        conn.execute(
            "DELETE FROM deleted_blocklist WHERE platform = ? AND account_id = ? AND cid = ?",
            (plat, row["account_id"], row["cid"]),
        )
    log_event("INFO", "trash", f"已从回收站恢复会话 [{plat}] {row['title']} ({row['cid']})", event_code="trash_restored", event_params={"platform": plat, "title": row["title"], "cid": row["cid"]})
    return {"ok": True, "id": conv_id}


@router.delete("/api/trash/{conv_id}/purge")
def purge_single_conversation(conv_id: int):
    """从回收站彻底删除单条会话及磁盘文件（保留防拉回名单）"""
    ts = now_str()
    affected_file_hashes: set[str] = set()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="会话不存在")
        plat = row["platform"] if "platform" in row.keys() and row["platform"] else "gemini"
        if plat == "files":
            affected_file_hashes = collect_hashes_for_conversations([conv_id])
        _add_blocklist(conn, plat, row["account_id"], row["cid"], row["title"], ts)
        fp = row["file_path"]
        conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
    _delete_disk_file(fp)
    if affected_file_hashes:
        recalculate_and_gc_originals(affected_file_hashes)
    log_event("INFO", "trash", f"彻底删除会话 [{plat}] {row['title']} ({row['cid']})", event_code="trash_purged", event_params={"platform": plat, "title": row["title"], "cid": row["cid"]})
    return {"ok": True, "id": conv_id}


@router.get("/api/trash/blocklist")
def list_blocklist(platform: str | None = None, limit: int = 300):
    safe_limit = max(1, min(limit, 1000))
    where = []
    params: list = []
    if is_valid_platform(platform):
        where.append("b.platform = ?")
        params.append(platform)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT b.id, b.platform, b.account_id, a.name AS account_name, b.cid, b.title, b.deleted_at
            FROM deleted_blocklist b
            LEFT JOIN accounts a ON a.id = b.account_id
            {where_sql}
            ORDER BY b.id DESC
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
        total = conn.execute(f"SELECT COUNT(*) FROM deleted_blocklist b {where_sql}", params).fetchone()[0]
    return {"total": total, "items": [dict(r) for r in rows]}


@router.delete("/api/trash/blocklist/{item_id}")
def revoke_blocklist_item(item_id: int):
    """撤销删除名单条目，后续同步可重新拉回"""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM deleted_blocklist WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="删除名单记录不存在")
        conn.execute("DELETE FROM deleted_blocklist WHERE id = ?", (item_id,))
    log_event("INFO", "trash", f"撤销删除名单 [{row['platform']}] {row['cid']}", event_code="blocklist_revoked", event_params={"platform": row["platform"], "cid": row["cid"]})
    return {"ok": True, "id": item_id}


def _resolve_scope(payload: ScopePurgePreviewRequest) -> tuple[str, list[Any], str]:
    if payload.scope == "platform":
        if not is_valid_platform(payload.platform):
            raise HTTPException(status_code=400, detail="无效的平台参数")
        return "platform = ?", [payload.platform], f"DELETE {payload.platform}"
    if not payload.account_id:
        raise HTTPException(status_code=400, detail="请选择目标账号")
    with get_conn() as conn:
        acc = conn.execute("SELECT id, name FROM accounts WHERE id = ?", (payload.account_id,)).fetchone()
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    return "account_id = ?", [acc["id"]], f"DELETE {acc['name']}"


@router.post("/api/trash/purge-scope/preview")
def preview_scope_purge(payload: ScopePurgePreviewRequest):
    """第 3 层预览：计算按平台/账号全量删除影响数量与所需确认词"""
    where_sql, params, confirm_word = _resolve_scope(payload)
    with get_conn() as conn:
        count = conn.execute(f"SELECT COUNT(*) FROM conversations WHERE {where_sql}", params).fetchone()[0]
    return {
        "scope": payload.scope,
        "count": count,
        "confirm_word": confirm_word,
    }


@router.post("/api/trash/purge-scope")
def execute_scope_purge(payload: ScopePurgeRequest):
    """第 3 层执行：危险区按平台/账号全量删除（严格校验确认词）"""
    where_sql, params, confirm_word = _resolve_scope(payload)
    if payload.confirm_text.strip() != confirm_word:
        raise HTTPException(status_code=400, detail=f"确认词不匹配，请输入：{confirm_word}")

    ts = now_str()
    file_paths: list[str] = []
    affected_file_hashes: set[str] = set()
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, platform, account_id, cid, title, file_path FROM conversations WHERE {where_sql}",
            params,
        ).fetchall()
        file_conv_ids = [int(r["id"]) for r in rows if (r["platform"] or "") == "files"]
        if file_conv_ids:
            affected_file_hashes = collect_hashes_for_conversations(file_conv_ids)
        for r in rows:
            if payload.add_to_blocklist:
                _add_blocklist(conn, r["platform"] or "gemini", r["account_id"], r["cid"], r["title"], ts)
            if r["file_path"]:
                file_paths.append(r["file_path"])
        conn.execute(f"DELETE FROM conversations WHERE {where_sql}", params)

    for fp in file_paths:
        _delete_disk_file(fp)
    if affected_file_hashes:
        recalculate_and_gc_originals(affected_file_hashes)
    log_event(
        "WARNING",
        "trash",
        f"危险区全量删除完成 (scope={payload.scope}, confirm={confirm_word}, count={len(rows)}, blocklisted={payload.add_to_blocklist})",
        event_code="trash_danger_purge",
        event_params={"scope": payload.scope, "count": len(rows), "blocklisted": payload.add_to_blocklist},
    )
    return {
        "ok": True,
        "deleted_count": len(rows),
        "blocklisted": payload.add_to_blocklist,
        "confirm_word": confirm_word,
    }
