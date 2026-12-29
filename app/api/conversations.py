"""4. 会话浏览 API"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, HTTPException

from app.db import get_conn
from app.platforms import is_valid_platform

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


def _extract_webfetch_meta(m_obj: dict) -> dict:
    keys = (
        "url",
        "folder",
        "bookmark_year",
        "bookmark_only",
        "probe_status",
        "probe_http_status",
        "final_url",
        "page_title",
        "title_drift",
        "probe_checked_at",
        "probe_error",
        "prev_probe_status",
        "probe_changed",
    )
    return {k: m_obj.get(k) for k in keys if k in m_obj and m_obj.get(k) is not None}


def is_conversation_complete(platform: str | None, extra_meta: str | None) -> bool:
    plat = platform or "gemini"
    if plat == "github":
        try:
            meta = json.loads(extra_meta or "{}")
            return bool(meta.get("deepwiki_indexed"))
        except Exception:
            return False
    if plat == "files":
        try:
            meta = json.loads(extra_meta or "{}")
            return meta.get("conversion_status") == "success"
        except Exception:
            return False
    if plat != "ai_mode":
        return True
    try:
        meta = json.loads(extra_meta or "{}")
        return bool(meta.get("has_model_reply"))
    except Exception:
        return False


def completeness_where_clause(completeness: str | None) -> str:
    val = (completeness or "").strip().lower()
    if val == "complete":
        return (
            "((c.platform NOT IN ('ai_mode', 'github', 'files')) "
            "OR (c.platform = 'ai_mode' AND c.extra_meta LIKE '%\"has_model_reply\": true%') "
            "OR (c.platform = 'github' AND c.extra_meta LIKE '%\"deepwiki_indexed\": true%') "
            "OR (c.platform = 'files' AND c.extra_meta LIKE '%\"conversion_status\": \"success\"%'))"
        )
    if val == "incomplete":
        return (
            "((c.platform = 'ai_mode' AND (c.extra_meta IS NULL OR c.extra_meta NOT LIKE '%\"has_model_reply\": true%')) "
            "OR (c.platform = 'github' AND (c.extra_meta IS NULL OR c.extra_meta NOT LIKE '%\"deepwiki_indexed\": true%')) "
            "OR (c.platform = 'files' AND (c.extra_meta IS NULL OR c.extra_meta NOT LIKE '%\"conversion_status\": \"success\"%')))"
        )
    if val in ("failed", "empty", "pending", "success"):
        return f"(c.platform = 'files' AND c.extra_meta LIKE '%\"conversion_status\": \"{val}\"%')"
    return ""

SORT_COLUMN_MAP = {
    "date": "c.remote_timestamp",
    "title": "c.title COLLATE NOCASE",
    "turns": "c.turn_count",
}
SORT_ORDER_MAP = {
    "asc": "ASC",
    "desc": "DESC",
}


@router.get("")
def list_conversations(
    platform: str | None = None,
    account_id: int | None = None,
    date: str | None = None,
    keyword: str | None = None,
    change_status: str | None = None,
    completeness: str | None = None,
    sort: str = "date",
    order: str = "desc",
    limit: int = 100,
    offset: int = 0,
):
    where = ["(c.deleted_at IS NULL OR c.deleted_at = '')"]
    params: list = []

    if is_valid_platform(platform):
        where.append("c.platform = ?")
        params.append(platform)
    if account_id is not None:
        where.append("c.account_id = ?")
        params.append(account_id)
    if date:
        where.append("c.conv_date = ?")
        params.append(date.strip())
    if change_status in ("new", "updated"):
        where.append("c.change_status = ?")
        params.append(change_status)
    comp_clause = completeness_where_clause(completeness)
    if comp_clause:
        where.append(comp_clause)
    if keyword:
        kw = f"%{keyword.strip()}%"
        where.append("(c.title LIKE ? OR c.cid LIKE ?)")
        params.extend([kw, kw])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    safe_limit = max(1, min(limit, 200))
    safe_offset = max(0, offset)
    sort_key = sort.lower().strip() if sort else "date"
    order_key = order.lower().strip() if order else "desc"
    if sort_key not in SORT_COLUMN_MAP:
        sort_key = "date"
    if order_key not in SORT_ORDER_MAP:
        order_key = "desc"
    sort_col = SORT_COLUMN_MAP[sort_key]
    sort_dir = SORT_ORDER_MAP[order_key]

    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM conversations c {where_sql}",
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT c.id, c.platform, c.account_id, a.name AS account_name, c.cid, c.title,
                   c.is_pinned, c.remote_timestamp, c.conv_date, c.turn_count,
                   c.change_status, c.extra_meta, c.first_synced_at, c.last_synced_at
            FROM conversations c
            JOIN accounts a ON a.id = c.account_id
            {where_sql}
            ORDER BY {sort_col} {sort_dir}, c.id {sort_dir}
            LIMIT ? OFFSET ?
            """,
            [*params, safe_limit, safe_offset],
        ).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        plat = d.get("platform") or "gemini"
        raw_meta = d.pop("extra_meta", "")
        d["is_complete"] = is_conversation_complete(plat, raw_meta)
        rel_path = ""
        if raw_meta:
            try:
                m_obj = json.loads(raw_meta)
                if isinstance(m_obj, dict):
                    if m_obj.get("rel_path"):
                        rel_path = str(m_obj["rel_path"])
                    if plat == "github":
                        d["deepwiki_indexed"] = bool(m_obj.get("deepwiki_indexed"))
                        if m_obj.get("deepwiki_url"):
                            d["deepwiki_url"] = str(m_obj["deepwiki_url"])
                    elif plat == "web_fetch":
                        d["wf_meta"] = _extract_webfetch_meta(m_obj)
                    elif plat == "files":
                        d["file_meta"] = {
                            "original_filename": m_obj.get("original_filename", d["title"]),
                            "format": m_obj.get("format", ""),
                            "size_bytes": m_obj.get("size_bytes", 0),
                            "sha256": m_obj.get("sha256", ""),
                            "converted_at": m_obj.get("converted_at", ""),
                            "conversion_status": m_obj.get("conversion_status", "success"),
                            "error_code": m_obj.get("error_code", ""),
                            "error_message": m_obj.get("error_message", ""),
                            "version_no": m_obj.get("version_no", 1),
                            "version_count": m_obj.get("version_count", 1),
                            "from_zip": m_obj.get("from_zip", ""),
                        }
            except Exception:
                pass
        if rel_path:
            d["rel_path"] = rel_path
        items.append(d)
    return {
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
        "sort": sort_key,
        "order": order_key,
        "has_more": (safe_offset + len(items)) < total,
        "items": items,
    }


@router.get("/{conv_id}")
def get_conversation_detail(conv_id: int):
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT c.*, a.name AS account_name
            FROM conversations c
            JOIN accounts a ON a.id = c.account_id
            WHERE c.id = ?
            """,
            (conv_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="会话不存在")

    content = ""
    file_path = row["file_path"]
    if file_path and Path(file_path).exists():
        content = Path(file_path).read_text(encoding="utf-8", errors="replace")
    else:
        content = "_本地 Markdown 文件不存在，可能已被移动或清理，请重新同步该账号。_"

    return {
        "conversation": {
            "id": row["id"],
            "platform": row["platform"] if "platform" in row.keys() and row["platform"] else "gemini",
            "account_id": row["account_id"],
            "account_name": row["account_name"],
            "cid": row["cid"],
            "title": row["title"],
            "is_pinned": bool(row["is_pinned"]),
            "remote_timestamp": row["remote_timestamp"],
            "conv_date": row["conv_date"],
            "file_path": row["file_path"],
            "turn_count": row["turn_count"],
            "change_status": row["change_status"],
            "is_complete": is_conversation_complete(
                row["platform"] if "platform" in row.keys() else "gemini",
                row["extra_meta"] if "extra_meta" in row.keys() else "",
            ),
            "deepwiki_indexed": (
                is_conversation_complete("github", row["extra_meta"] if "extra_meta" in row.keys() else "")
                if (row["platform"] if "platform" in row.keys() else "") == "github"
                else None
            ),
            "deepwiki_url": (
                (json.loads(row["extra_meta"] or "{}").get("deepwiki_url") or "")
                if (row["platform"] if "platform" in row.keys() else "") == "github"
                else ""
            ),
            "file_meta": (
                json.loads(row["extra_meta"] or "{}")
                if (row["platform"] if "platform" in row.keys() else "") == "files"
                else None
            ),
            "first_synced_at": row["first_synced_at"],
            "last_synced_at": row["last_synced_at"],
            "deleted_at": row["deleted_at"] if "deleted_at" in row.keys() else "",
            "wf_meta": (
                _extract_webfetch_meta(json.loads(row["extra_meta"] or "{}"))
                if (row["platform"] if "platform" in row.keys() else "") == "web_fetch" and row["extra_meta"]
                else None
            ),
        },
        "markdown": content,
    }
