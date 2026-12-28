"""WebDAV Notes 平台模块：凭证哈希、安全路径校验与本地笔记索引落盘"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_conn, get_setting, now_str
from app.logging_util import log_event

NOTE_EXTENSIONS = {".md", ".markdown", ".txt", ".org", ".rst"}
IGNORED_DIR_NAMES = {".git", ".obsidian", ".trash", ".stfolder", "__pycache__", "node_modules"}
MAX_UPLOAD_BYTES = int(os.environ.get("GSD_WEBDAV_MAX_BYTES", str(50 * 1024 * 1024)))
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.DOTALL)
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$", re.MULTILINE)


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    actual_salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        actual_salt.encode("utf-8"),
        120_000,
    ).hex()
    return digest, actual_salt


def verify_password(password: str, expected_hash: str, salt: str) -> bool:
    if not password or not expected_hash or not salt:
        return False
    candidate, _ = hash_password(password, salt=salt)
    return hmac.compare_digest(candidate, expected_hash)


def generate_secret_password(length: int = 24) -> str:
    return secrets.token_urlsafe(length)


def sanitize_slug(raw: str) -> str:
    s = (raw or "").strip().lower()
    s = _SLUG_RE.sub("-", s).strip("-_")
    if not s:
        s = f"notes-{secrets.token_hex(4)}"
    return s[:48]


def default_webdav_dir(slug: str) -> Path:
    storage_root = Path(get_setting("storage_root", str(DEFAULT_STORAGE_ROOT))).expanduser().resolve()
    return (storage_root / "webdav" / sanitize_slug(slug)).resolve()


def resolve_endpoint_root_dir(raw_dir: str | None, slug: str) -> Path:
    """将用户配置的目录解析为规范绝对路径。留空则默认 <storage_root>/webdav/<slug>。"""
    text = (raw_dir or "").strip()
    if not text:
        target = default_webdav_dir(slug)
    else:
        p = Path(text).expanduser()
        if p.is_absolute():
            target = p.resolve()
        else:
            storage_root = Path(get_setting("storage_root", str(DEFAULT_STORAGE_ROOT))).expanduser().resolve()
            target = (storage_root / "webdav" / p).resolve()
            if not target.is_relative_to(storage_root / "webdav"):
                raise ValueError("Relative directory must stay inside storage_root/webdav")
    target.mkdir(parents=True, exist_ok=True)
    return target


def safe_resolve_child(root_dir: Path, rel_path: str) -> Path:
    """安全解析 WebDAV 请求路径，严防目录穿越与符号链接逃逸。"""
    if "\x00" in rel_path:
        raise ValueError("Null byte in path")
    clean = rel_path.replace("\\", "/").lstrip("/")
    root_resolved = root_dir.resolve()
    target = (root_resolved / clean).resolve() if clean else root_resolved
    if target != root_resolved and not target.is_relative_to(root_resolved):
        raise ValueError("Path escapes endpoint root directory")
    return target


def is_ignored_rel_path(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    for part in parts:
        if part in IGNORED_DIR_NAMES:
            return True
        if part.startswith("._"):
            return True
    return False


def is_indexable_note(rel_path: str) -> bool:
    if is_ignored_rel_path(rel_path):
        return False
    p = Path(rel_path)
    if p.name.startswith("."):
        return False
    return p.suffix.lower() in NOTE_EXTENSIONS


def note_cid(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lstrip("/")
    return "wd_" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _extract_title_and_units(file_path: Path, rel_path: str) -> tuple[str, int, str]:
    """提取笔记标题、非空行数和 UTC 日期。"""
    stat = file_path.stat()
    conv_date = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
    fallback_title = Path(rel_path).stem or Path(rel_path).name
    non_empty_lines = 0
    title = fallback_title
    try:
        raw = file_path.read_text(encoding="utf-8", errors="replace")
        body = _FRONTMATTER_RE.sub("", raw, count=1)
        m = _HEADING_RE.search(body)
        if m:
            candidate = m.group(1).strip()
            if candidate:
                title = candidate[:200]
        non_empty_lines = sum(1 for line in body.splitlines() if line.strip())
    except OSError:
        pass
    return title, non_empty_lines, conv_date


def index_note_file(account_id: int, root_dir: Path, file_path: Path) -> str:
    """将单个 WebDAV 笔记文件索引进 conversations 表，返回 'new' | 'updated' | 'unchanged' | 'skipped'。"""
    root_resolved = root_dir.resolve()
    fp_resolved = file_path.resolve()
    if not fp_resolved.exists() or not fp_resolved.is_file():
        return "skipped"
    if not fp_resolved.is_relative_to(root_resolved):
        return "skipped"
    rel_path = fp_resolved.relative_to(root_resolved).as_posix()
    if not is_indexable_note(rel_path):
        return "skipped"

    stat = fp_resolved.stat()
    remote_ts = float(stat.st_mtime)
    title, line_count, conv_date = _extract_title_and_units(fp_resolved, rel_path)
    cid = note_cid(rel_path)
    extra_meta = json.dumps(
        {
            "source": "webdav",
            "rel_path": rel_path,
            "size": stat.st_size,
            "ext": fp_resolved.suffix.lower(),
        },
        ensure_ascii=False,
    )
    now_ts = now_str()

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id, title, remote_timestamp, file_path, turn_count, extra_meta, deleted_at FROM conversations WHERE account_id = ? AND cid = ?",
            (account_id, cid),
        ).fetchone()
        if not existing:
            conn.execute(
                """
                INSERT INTO conversations (
                    platform, account_id, cid, title, is_pinned, remote_timestamp,
                    conv_date, file_path, turn_count, change_status, extra_meta,
                    first_synced_at, last_synced_at, deleted_at
                ) VALUES ('webdav', ?, ?, ?, 0, ?, ?, ?, ?, 'new', ?, ?, ?, '')
                """,
                (
                    account_id,
                    cid,
                    title,
                    remote_ts,
                    conv_date,
                    str(fp_resolved),
                    line_count,
                    extra_meta,
                    now_ts,
                    now_ts,
                ),
            )
            return "new"

        same_ts = abs(float(existing["remote_timestamp"] or 0) - remote_ts) < 0.001
        same_title = (existing["title"] or "") == title
        same_path = (existing["file_path"] or "") == str(fp_resolved)
        was_deleted = bool(existing["deleted_at"])
        if same_ts and same_title and same_path and not was_deleted:
            return "unchanged"

        conn.execute(
            """
            UPDATE conversations
            SET title = ?, remote_timestamp = ?, conv_date = ?, file_path = ?,
                turn_count = ?, change_status = 'updated', extra_meta = ?,
                last_synced_at = ?, deleted_at = ''
            WHERE id = ?
            """,
            (title, remote_ts, conv_date, str(fp_resolved), line_count, extra_meta, now_ts, existing["id"]),
        )
        return "updated"


def remove_note_index(account_id: int, root_dir: Path, target_path: Path, is_dir: bool = False) -> int:
    """删除文件/目录时同步清理 conversations 中对应索引记录。"""
    root_resolved = root_dir.resolve()
    target_resolved = target_path.resolve()
    if not target_resolved.is_relative_to(root_resolved):
        return 0
    prefix = str(target_resolved)
    with get_conn() as conn:
        if is_dir:
            sep_prefix = prefix.rstrip("/") + "/"
            cur = conn.execute(
                "DELETE FROM conversations WHERE account_id = ? AND platform = 'webdav' AND (file_path = ? OR file_path LIKE ?)",
                (account_id, prefix, f"{sep_prefix}%"),
            )
        else:
            cur = conn.execute(
                "DELETE FROM conversations WHERE account_id = ? AND platform = 'webdav' AND file_path = ?",
                (account_id, prefix),
            )
        return int(cur.rowcount or 0)


def scan_webdav_account(account_id: int, trigger_type: str = "manual") -> dict[str, Any]:
    """全量扫描某个 WebDAV Endpoint 的目录，增量更新 conversations 索引并记录 sync_runs。"""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT e.*, a.name AS account_name
            FROM webdav_endpoints e
            JOIN accounts a ON a.id = e.account_id
            WHERE e.account_id = ?
            """,
            (account_id,),
        ).fetchone()
    if not row:
        raise ValueError(f"WebDAV endpoint not found for account_id={account_id}")

    ep = dict(row)
    root_dir = Path(ep["root_dir"]).expanduser().resolve()
    root_dir.mkdir(parents=True, exist_ok=True)
    started_at = now_str()

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at)
            VALUES ('webdav', ?, ?, ?, 'running', ?)
            """,
            (account_id, ep["account_name"], trigger_type, started_at),
        )
        run_id = int(cur.lastrowid)

    added = 0
    updated = 0
    unchanged = 0
    failed = 0
    total_found = 0
    seen_cids: set[str] = set()

    try:
        for dirpath, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIR_NAMES and not d.startswith(".")]
            for fname in filenames:
                fp = Path(dirpath) / fname
                try:
                    rel_path = fp.resolve().relative_to(root_dir).as_posix()
                except ValueError:
                    continue
                if not is_indexable_note(rel_path):
                    continue
                total_found += 1
                seen_cids.add(note_cid(rel_path))
                try:
                    st = index_note_file(account_id, root_dir, fp)
                    if st == "new":
                        added += 1
                    elif st == "updated":
                        updated += 1
                    elif st == "unchanged":
                        unchanged += 1
                except Exception:
                    failed += 1

        # 清理磁盘上已不存在的索引记录
        removed = 0
        with get_conn() as conn:
            db_rows = conn.execute(
                "SELECT id, cid FROM conversations WHERE account_id = ? AND platform = 'webdav'",
                (account_id,),
            ).fetchall()
            for r in db_rows:
                if r["cid"] not in seen_cids:
                    conn.execute("DELETE FROM conversations WHERE id = ?", (r["id"],))
                    removed += 1

        status = "success" if failed == 0 else "partial"
        finished_at = now_str()
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE sync_runs
                SET status = ?, finished_at = ?, total_found = ?, added_count = ?,
                    updated_count = ?, unchanged_count = ?, failed_count = ?
                WHERE id = ?
                """,
                (status, finished_at, total_found, added, updated, unchanged, failed, run_id),
            )
            conn.execute(
                """
                UPDATE accounts
                SET last_sync_at = ?, last_sync_status = ?, cookie_status = 'valid',
                    cookie_count = 1, cookie_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    finished_at,
                    status,
                    f"Indexed {total_found} note(s) from WebDAV directory",
                    finished_at,
                    account_id,
                ),
            )
        log_event(
            "INFO",
            "webdav",
            f"WebDAV scan finished for {ep['account_name']}: found={total_found} add={added} upd={updated} unch={unchanged} rm={removed}",
            event_code="webdav_scan_done",
            event_params={
                "account": ep["account_name"],
                "found": total_found,
                "added": added,
                "updated": updated,
                "unchanged": unchanged,
                "removed": removed,
                "failed": failed,
            },
        )
        return {
            "status": status,
            "run_id": run_id,
            "total": total_found,
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "removed": removed,
            "failed": failed,
        }
    except Exception as exc:
        finished_at = now_str()
        with get_conn() as conn:
            conn.execute(
                "UPDATE sync_runs SET status='failed', finished_at=?, error_message=? WHERE id=?",
                (finished_at, str(exc), run_id),
            )
            conn.execute(
                "UPDATE accounts SET last_sync_at=?, last_sync_status='failed', updated_at=? WHERE id=?",
                (finished_at, finished_at, account_id),
            )
        raise
