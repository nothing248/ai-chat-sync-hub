"""SQLite 数据库封装"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from app.config import DB_PATH, DEFAULT_SETTINGS, ensure_dirs


def now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    ensure_dirs()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL DEFAULT 'gemini',
                name TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                source_mode TEXT NOT NULL DEFAULT 'local',
                remote_host_id INTEGER,
                cookie_path TEXT NOT NULL DEFAULT '',
                shared_cookie_account_id INTEGER,
                cookie_count INTEGER NOT NULL DEFAULT 0,
                cookie_updated_at TEXT DEFAULT '',
                cookie_status TEXT NOT NULL DEFAULT 'missing',
                cookie_checked_at TEXT DEFAULT '',
                cookie_message TEXT DEFAULT '',
                last_sync_at TEXT DEFAULT '',
                last_sync_status TEXT DEFAULT '',
                schedule_enabled INTEGER,
                schedule_time TEXT NOT NULL DEFAULT '',
                last_scheduled_date TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL DEFAULT 'gemini',
                account_id INTEGER NOT NULL,
                cid TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                is_pinned INTEGER NOT NULL DEFAULT 0,
                remote_timestamp REAL NOT NULL DEFAULT 0,
                conv_date TEXT NOT NULL DEFAULT '',
                file_path TEXT NOT NULL DEFAULT '',
                turn_count INTEGER NOT NULL DEFAULT 0,
                change_status TEXT NOT NULL DEFAULT 'new',
                extra_meta TEXT DEFAULT '',
                first_synced_at TEXT NOT NULL,
                last_synced_at TEXT NOT NULL,
                FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE,
                UNIQUE(account_id, cid)
            );

            CREATE TABLE IF NOT EXISTS sync_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL DEFAULT 'gemini',
                account_id INTEGER,
                account_name TEXT NOT NULL DEFAULT '',
                trigger_type TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'running',
                started_at TEXT NOT NULL,
                finished_at TEXT DEFAULT '',
                total_found INTEGER NOT NULL DEFAULT 0,
                added_count INTEGER NOT NULL DEFAULT 0,
                updated_count INTEGER NOT NULL DEFAULT 0,
                unchanged_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                error_category TEXT DEFAULT '',
                error_message TEXT DEFAULT '',
                FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                level TEXT NOT NULL,
                source TEXT NOT NULL,
                message TEXT NOT NULL,
                event_code TEXT NOT NULL DEFAULT '',
                event_params TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deleted_blocklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                account_id INTEGER NOT NULL,
                cid TEXT NOT NULL,
                title TEXT DEFAULT '',
                deleted_at TEXT NOT NULL,
                UNIQUE(platform, account_id, cid)
            );

            CREATE TABLE IF NOT EXISTS cli_remote_hosts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                host TEXT NOT NULL,
                port INTEGER NOT NULL DEFAULT 22,
                username TEXT NOT NULL,
                key_path TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_probe_at TEXT DEFAULT '',
                last_probe_json TEXT DEFAULT '',
                last_sync_at TEXT DEFAULT '',
                last_sync_status TEXT DEFAULT '',
                last_sync_message TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS webdav_endpoints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL UNIQUE,
                slug TEXT NOT NULL UNIQUE,
                username TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                root_dir TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                allow_write INTEGER NOT NULL DEFAULT 1,
                last_access_at TEXT DEFAULT '',
                last_write_at TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS bookmark_import_jobs (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'parsed',
                total_raw INTEGER NOT NULL DEFAULT 0,
                skipped_non_http INTEGER NOT NULL DEFAULT 0,
                skipped_reasons_json TEXT NOT NULL DEFAULT '{}',
                unique_count INTEGER NOT NULL DEFAULT 0,
                file_duplicates INTEGER NOT NULL DEFAULT 0,
                existing_duplicates INTEGER NOT NULL DEFAULT 0,
                new_count INTEGER NOT NULL DEFAULT 0,
                probed_count INTEGER NOT NULL DEFAULT 0,
                concurrency INTEGER NOT NULL DEFAULT 10,
                timeout_seconds INTEGER NOT NULL DEFAULT 8,
                stats_json TEXT NOT NULL DEFAULT '{}',
                fetch_status TEXT NOT NULL DEFAULT 'idle',
                fetch_total INTEGER NOT NULL DEFAULT 0,
                fetch_done INTEGER NOT NULL DEFAULT 0,
                fetch_ok INTEGER NOT NULL DEFAULT 0,
                fetch_failed INTEGER NOT NULL DEFAULT 0,
                meta_saved INTEGER NOT NULL DEFAULT 0,
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS bookmark_import_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                url TEXT NOT NULL,
                canonical_url TEXT NOT NULL,
                cid TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                domain TEXT NOT NULL DEFAULT '',
                folder TEXT NOT NULL DEFAULT '',
                add_date TEXT NOT NULL DEFAULT '',
                add_year TEXT NOT NULL DEFAULT '',
                is_existing INTEGER NOT NULL DEFAULT 0,
                probe_status TEXT NOT NULL DEFAULT 'pending',
                probe_http_status INTEGER,
                final_url TEXT NOT NULL DEFAULT '',
                page_title TEXT NOT NULL DEFAULT '',
                title_drift INTEGER NOT NULL DEFAULT 0,
                probe_error TEXT NOT NULL DEFAULT '',
                probe_checked_at TEXT NOT NULL DEFAULT '',
                selected INTEGER NOT NULL DEFAULT 0,
                fetch_status TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(job_id) REFERENCES bookmark_import_jobs(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS file_originals (
                sha256 TEXT PRIMARY KEY,
                ext TEXT NOT NULL DEFAULT '',
                storage_rel_path TEXT NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                ref_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS file_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                account_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                ext TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                converted_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'success',
                version_no INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS file_ingest_jobs (
                id TEXT PRIMARY KEY,
                account_id INTEGER NOT NULL,
                account_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'running',
                total_files INTEGER NOT NULL DEFAULT 0,
                processed_files INTEGER NOT NULL DEFAULT 0,
                added_count INTEGER NOT NULL DEFAULT 0,
                updated_count INTEGER NOT NULL DEFAULT 0,
                skipped_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                deleted_conflict_count INTEGER NOT NULL DEFAULT 0,
                current_file TEXT NOT NULL DEFAULT '',
                stop_requested INTEGER NOT NULL DEFAULT 0,
                results_json TEXT NOT NULL DEFAULT '[]',
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_conv_account_date ON conversations(account_id, conv_date);
            CREATE INDEX IF NOT EXISTS idx_conv_cid ON conversations(cid);
            CREATE INDEX IF NOT EXISTS idx_sync_runs_started ON sync_runs(started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_logs_id ON logs(id DESC);
            CREATE INDEX IF NOT EXISTS idx_bm_items_job ON bookmark_import_items(job_id);
            CREATE INDEX IF NOT EXISTS idx_bm_items_job_status ON bookmark_import_items(job_id, probe_status);
            CREATE INDEX IF NOT EXISTS idx_bm_items_job_folder ON bookmark_import_items(job_id, folder);
            CREATE INDEX IF NOT EXISTS idx_file_versions_conv ON file_versions(conversation_id, version_no DESC);
            CREATE INDEX IF NOT EXISTS idx_file_versions_sha ON file_versions(sha256);
            CREATE INDEX IF NOT EXISTS idx_file_ingest_jobs_updated ON file_ingest_jobs(updated_at DESC);

            CREATE TABLE IF NOT EXISTS retrieval_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                platform TEXT NOT NULL,
                cid TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                file_path TEXT NOT NULL DEFAULT '',
                chunk_index INTEGER NOT NULL,
                heading TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                char_count INTEGER NOT NULL DEFAULT 0,
                embedding BLOB,
                embedding_model TEXT NOT NULL DEFAULT '',
                embedding_dim INTEGER NOT NULL DEFAULT 0,
                embedding_status TEXT NOT NULL DEFAULT 'pending',
                embedding_error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
                UNIQUE(conversation_id, chunk_index)
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS retrieval_chunks_fts USING fts5(
                chunk_id UNINDEXED,
                title,
                heading,
                content,
                tokenize='unicode61'
            );

            CREATE TABLE IF NOT EXISTS retrieval_index_jobs (
                id TEXT PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'incremental',
                force_reembed INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'running',
                total_docs INTEGER NOT NULL DEFAULT 0,
                processed_docs INTEGER NOT NULL DEFAULT 0,
                deleted_docs INTEGER NOT NULL DEFAULT 0,
                total_chunks INTEGER NOT NULL DEFAULT 0,
                embedded_chunks INTEGER NOT NULL DEFAULT 0,
                skipped_chunks INTEGER NOT NULL DEFAULT 0,
                failed_chunks INTEGER NOT NULL DEFAULT 0,
                pending_chunks INTEGER NOT NULL DEFAULT 0,
                current_doc TEXT NOT NULL DEFAULT '',
                stop_requested INTEGER NOT NULL DEFAULT 0,
                error_code TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                retry_after_at TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT 'gemini',
                model TEXT NOT NULL DEFAULT '',
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_conv ON retrieval_chunks(conversation_id);
            CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_platform ON retrieval_chunks(platform);
            CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_status ON retrieval_chunks(embedding_status);
            CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_hash ON retrieval_chunks(content_hash);
            CREATE INDEX IF NOT EXISTS idx_retrieval_jobs_updated ON retrieval_index_jobs(updated_at DESC);
            """
        )
        # 兼容旧库平滑迁移（幂等）
        job_cols = {r["name"] for r in conn.execute("PRAGMA table_info(retrieval_index_jobs)").fetchall()}
        if "consecutive_failures" not in job_cols:
            conn.execute("ALTER TABLE retrieval_index_jobs ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0")
        if "retry_after_at" not in job_cols:
            conn.execute("ALTER TABLE retrieval_index_jobs ADD COLUMN retry_after_at TEXT NOT NULL DEFAULT ''")
        acc_cols = {r["name"] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
        if "platform" not in acc_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN platform TEXT NOT NULL DEFAULT 'gemini'")
        if "shared_cookie_account_id" not in acc_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN shared_cookie_account_id INTEGER")
        if "source_mode" not in acc_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN source_mode TEXT NOT NULL DEFAULT 'local'")
        if "remote_host_id" not in acc_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN remote_host_id INTEGER")
        if "schedule_enabled" not in acc_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN schedule_enabled INTEGER")
        if "schedule_time" not in acc_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN schedule_time TEXT NOT NULL DEFAULT ''")
        if "last_scheduled_date" not in acc_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN last_scheduled_date TEXT NOT NULL DEFAULT ''")

        conv_cols = {r["name"] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
        log_cols = {r["name"] for r in conn.execute("PRAGMA table_info(logs)").fetchall()}
        if "event_code" not in log_cols:
            conn.execute("ALTER TABLE logs ADD COLUMN event_code TEXT NOT NULL DEFAULT ''")
        if "event_params" not in log_cols:
            conn.execute("ALTER TABLE logs ADD COLUMN event_params TEXT NOT NULL DEFAULT ''")
        if "platform" not in conv_cols:
            conn.execute("ALTER TABLE conversations ADD COLUMN platform TEXT NOT NULL DEFAULT 'gemini'")
        if "extra_meta" not in conv_cols:
            conn.execute("ALTER TABLE conversations ADD COLUMN extra_meta TEXT DEFAULT ''")
        if "deleted_at" not in conv_cols:
            conn.execute("ALTER TABLE conversations ADD COLUMN deleted_at TEXT DEFAULT ''")

        run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(sync_runs)").fetchall()}
        if "platform" not in run_cols:
            conn.execute("ALTER TABLE sync_runs ADD COLUMN platform TEXT NOT NULL DEFAULT 'gemini'")
        if "error_category" not in run_cols:
            conn.execute("ALTER TABLE sync_runs ADD COLUMN error_category TEXT DEFAULT ''")

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_accounts_platform ON accounts(platform);
            CREATE INDEX IF NOT EXISTS idx_conv_platform_date ON conversations(platform, conv_date);
            CREATE INDEX IF NOT EXISTS idx_conv_platform_ts ON conversations(platform, remote_timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_sync_runs_platform ON sync_runs(platform, id DESC);
            """
        )

        for k, v in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (k, v),
            )

    migrate_storage_layout()


def migrate_storage_layout() -> None:
    """将旧版 <storage_root>/<account>/ 无损迁移至 <storage_root>/<platform>/<account>/"""
    import shutil
    from pathlib import Path
    from app.config import DEFAULT_STORAGE_ROOT
    from app.platforms import PLATFORMS

    storage_root = Path(get_setting("storage_root", str(DEFAULT_STORAGE_ROOT))).expanduser().resolve()
    if not storage_root.exists():
        return

    platform_dirs = set(PLATFORMS.keys())
    moved_any = False
    with get_conn() as conn:
        accounts = conn.execute("SELECT id, name, platform FROM accounts").fetchall()
        for child in list(storage_root.iterdir()):
            if not child.is_dir() or child.name in platform_dirs:
                continue
            target_platform = "gemini"
            for acc in accounts:
                if acc["name"] == child.name:
                    target_platform = acc["platform"] or "gemini"
                    break
            dest_dir = storage_root / target_platform / child.name
            dest_dir.parent.mkdir(parents=True, exist_ok=True)
            old_prefix = str(child.resolve())
            new_prefix = str(dest_dir.resolve())
            if not dest_dir.exists():
                shutil.move(str(child), str(dest_dir))
            else:
                for item in list(child.iterdir()):
                    dst_item = dest_dir / item.name
                    if not dst_item.exists():
                        shutil.move(str(item), str(dst_item))
                try:
                    child.rmdir()
                except OSError:
                    pass
            rows = conn.execute(
                "SELECT id, file_path FROM conversations WHERE file_path LIKE ?",
                (f"{old_prefix}%",),
            ).fetchall()
            for r in rows:
                fp = r["file_path"]
                if fp.startswith(old_prefix):
                    new_fp = new_prefix + fp[len(old_prefix) :]
                    conn.execute("UPDATE conversations SET file_path = ? WHERE id = ?", (new_fp, r["id"]))
            moved_any = True

        # 幂等自愈：若物理文件已在 <storage_root>/<platform>/<account>/ 但 DB 仍为旧路径，自动更新
        root_str = str(storage_root)
        stale_rows = conn.execute("SELECT id, platform, file_path FROM conversations").fetchall()
        repaired = 0
        for r in stale_rows:
            fp = r["file_path"] or ""
            plat = r["platform"] or "gemini"
            if fp.startswith(root_str + "/") and f"/{plat}/" not in fp[len(root_str) :]:
                rel = fp[len(root_str) + 1 :]
                candidate = storage_root / plat / rel
                if candidate.exists():
                    conn.execute("UPDATE conversations SET file_path = ? WHERE id = ?", (str(candidate), r["id"]))
                    repaired += 1

    if moved_any or repaired:
        try:
            from app.logging_util import log_event

            log_event(
                "INFO",
                "migrate",
                f"存储目录分层迁移/修复完成 (moved={moved_any}, repaired_paths={repaired})",
                event_code="storage_migrated",
                event_params={"moved": moved_any, "repaired": repaired},
            )
        except Exception:
            pass


def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def get_all_settings() -> dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        data = dict(DEFAULT_SETTINGS)
        for r in rows:
            data[r["key"]] = r["value"]
        return data


def set_settings(values: dict[str, Any]) -> None:
    with get_conn() as conn:
        for k, v in values.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, str(v)),
            )


def get_blocklisted_cids(platform: str, account_id: int) -> set[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cid FROM deleted_blocklist WHERE platform = ? AND account_id = ?",
            (platform, account_id),
        ).fetchall()
    return {str(r["cid"]).lower() for r in rows}


def insert_log(
    timestamp: str,
    level: str,
    source: str,
    message: str,
    event_code: str = "",
    event_params: dict | None = None,
) -> None:
    import json

    params_json = json.dumps(event_params or {}, ensure_ascii=False) if event_params else ""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO logs (timestamp, level, source, message, event_code, event_params) VALUES (?, ?, ?, ?, ?, ?)",
            (timestamp, level, source, message, event_code or "", params_json),
        )
        # 仅保留最近 5000 条
        conn.execute(
            "DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT 5000)"
        )
