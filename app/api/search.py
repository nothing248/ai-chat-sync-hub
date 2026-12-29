"""全局跨平台搜索 API"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter

from app.api.conversations import (
    SORT_COLUMN_MAP,
    SORT_ORDER_MAP,
    _extract_webfetch_meta,
    completeness_where_clause,
    is_conversation_complete,
)
from app.db import get_conn
from app.platforms import PLATFORMS, is_valid_platform

router = APIRouter(prefix="/api/search", tags=["search"])


@router.get("")
def global_search(
    keyword: str = "",
    platform: str | None = None,
    account_id: int | None = None,
    date: str | None = None,
    completeness: str | None = None,
    sort: str = "date",
    order: str = "desc",
    limit: int = 50,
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
    comp_clause = completeness_where_clause(completeness)
    if comp_clause:
        where.append(comp_clause)
    kw = (keyword or "").strip()
    matched_file_ids: list[int] = []
    if kw:
        like_kw = f"%{kw}%"
        kw_lower = kw.lower()
        # Allow searching converted Markdown body for `files` platform entries
        if not platform or platform == "files":
            with get_conn() as conn:
                f_where = ["c.platform = 'files'", "(c.deleted_at IS NULL OR c.deleted_at = '')"]
                f_params: list = []
                if account_id is not None:
                    f_where.append("c.account_id = ?")
                    f_params.append(account_id)
                if date:
                    f_where.append("c.conv_date = ?")
                    f_params.append(date.strip())
                frows = conn.execute(
                    f"SELECT c.id, c.file_path FROM conversations c WHERE {' AND '.join(f_where)}",
                    f_params,
                ).fetchall()
            for fr in frows:
                fp = fr["file_path"]
                if not fp:
                    continue
                try:
                    p = Path(fp)
                    if p.exists() and p.is_file():
                        body = p.read_text(encoding="utf-8", errors="ignore")
                        if kw_lower in body.lower():
                            matched_file_ids.append(int(fr["id"]))
                except OSError:
                    continue
        if matched_file_ids:
            ph = ",".join("?" for _ in matched_file_ids)
            where.append(
                f"(c.title LIKE ? OR c.cid LIKE ? OR (c.platform IN ('webdav', 'files', 'web_fetch') AND c.extra_meta LIKE ?) OR c.id IN ({ph}))"
            )
            params.extend([like_kw, like_kw, like_kw, *matched_file_ids])
        else:
            where.append(
                "(c.title LIKE ? OR c.cid LIKE ? OR (c.platform IN ('webdav', 'files', 'web_fetch') AND c.extra_meta LIKE ?))"
            )
            params.extend([like_kw, like_kw, like_kw])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    safe_limit = max(1, min(limit, 200))
    safe_offset = max(0, offset)
    sort_key = sort.lower().strip() if sort in SORT_COLUMN_MAP else "date"
    order_key = order.lower().strip() if order in SORT_ORDER_MAP else "desc"
    sort_col = SORT_COLUMN_MAP[sort_key]
    sort_dir = SORT_ORDER_MAP[order_key]

    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM conversations c {where_sql}",
            params,
        ).fetchone()[0]
        by_platform_rows = conn.execute(
            f"SELECT c.platform, COUNT(*) AS cnt FROM conversations c {where_sql} GROUP BY c.platform",
            params,
        ).fetchall()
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

    counts_by_platform = {pid: 0 for pid in PLATFORMS}
    for r in by_platform_rows:
        counts_by_platform[r["platform"]] = r["cnt"]

    items = []
    for r in rows:
        d = dict(r)
        plat = d.get("platform") or "gemini"
        raw_meta = d.pop("extra_meta", "")
        d["is_complete"] = is_conversation_complete(plat, raw_meta)
        if raw_meta:
            try:
                m_obj = json.loads(raw_meta)
                if isinstance(m_obj, dict):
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
                            "conversion_status": m_obj.get("conversion_status", "success"),
                            "version_no": m_obj.get("version_no", 1),
                        }
            except Exception:
                pass
        items.append(d)
    return {
        "keyword": kw,
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
        "has_more": (safe_offset + len(items)) < total,
        "counts_by_platform": counts_by_platform,
        "items": items,
    }
