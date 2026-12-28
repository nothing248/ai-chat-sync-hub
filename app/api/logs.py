"""7. 日志查看 API"""
from __future__ import annotations

from fastapi import APIRouter

from app.db import get_conn
from app.logging_util import read_file_logs

router = APIRouter(prefix="/api/logs", tags=["logs"])


@router.get("")
def get_logs(level: str | None = None, keyword: str | None = None, limit: int = 200):
    safe_limit = max(1, min(limit, 1000))
    where = []
    params: list = []

    if level and level.upper() in ("INFO", "WARNING", "ERROR", "DEBUG"):
        where.append("level = ?")
        params.append(level.upper())
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        where.append("(message LIKE ? OR source LIKE ?)")
        params.extend([kw, kw])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, timestamp, level, source, message FROM logs {where_sql} ORDER BY id DESC LIMIT ?",
            [*params, safe_limit],
        ).fetchall()

    items = [dict(r) for r in reversed(rows)]
    return {"items": items, "count": len(items)}


@router.get("/file")
def get_file_logs(level: str | None = None, keyword: str | None = None, limit: int = 200):
    safe_limit = max(1, min(limit, 1000))
    lines = read_file_logs(limit=safe_limit, level=level, keyword=keyword)
    return {"lines": lines, "count": len(lines)}
