"""统一日志记录：写入文件与数据库/内存缓冲区，便于看板查看"""
from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone
from threading import Lock
from typing import Any

from app.config import LOG_FILE, ensure_dirs

_MAX_MEMORY_LOGS = 1000
_mem_logs: deque[dict[str, Any]] = deque(maxlen=_MAX_MEMORY_LOGS)
_mem_lock = Lock()
_initialized = False


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def setup_logging() -> logging.Logger:
    global _initialized
    logger = logging.getLogger("gsd")
    if _initialized:
        return logger
    ensure_dirs()
    logger.setLevel(logging.INFO)
    logger.propagate = False

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(formatter)
    logger.addHandler(sh)

    _initialized = True
    return logger


def log_event(
    level: str,
    source: str,
    message: str,
    *,
    event_code: str = "",
    event_params: dict[str, Any] | None = None,
) -> None:
    """记录一条结构化日志到内存缓冲区、日志文件（及 SQLite）"""
    logger = setup_logging()
    lvl = level.upper()
    ts = utc_now_iso()
    entry = {
        "timestamp": ts,
        "level": lvl,
        "source": source,
        "message": message,
        "event_code": event_code or "",
        "event_params": event_params or {},
    }
    with _mem_lock:
        _mem_logs.append(entry)

    log_fn = getattr(logger, lvl.lower(), logger.info)
    code_prefix = f"({event_code}) " if event_code else ""
    log_fn(f"[{source}] {code_prefix}{message}")

    try:
        from app.db import insert_log

        insert_log(ts, lvl, source, message, event_code=event_code, event_params=event_params)
    except Exception:
        # 避免日志写入失败导致主流程中断
        pass


def read_file_logs(limit: int = 200, level: str | None = None, keyword: str | None = None) -> list[dict[str, Any]]:
    """从日志文件末尾读取日志行"""
    ensure_dirs()
    if not LOG_FILE.exists():
        return []
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    results: list[dict[str, Any]] = []
    lvl_filter = level.upper().strip() if level else ""
    kw = keyword.lower().strip() if keyword else ""

    for line in reversed(lines):
        if lvl_filter and f"[{lvl_filter}]" not in line:
            continue
        if kw and kw not in line.lower():
            continue
        results.append({"raw": line})
        if len(results) >= limit:
            break
    results.reverse()
    return results
