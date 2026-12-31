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


_EN_LOG_TEMPLATES: dict[str, str] = {
    "account_cookie_dbsc_detected": "Account {account} uploaded DBSC device-bound cookies ({cookies}); server keepalive cannot prevent ~1-2h expiry",
    "account_cookie_shared_session": "Account {account} shares Google session fp={fingerprint} with [{shared_with}]; reused single cookie file",
    "account_cookie_uploaded": "Account {account} uploaded/updated cookies ({count} entries)",
    "account_created": "Account created [{platform}] ({source}): {name}",
    "account_deleted": "Deleted account {account}",
    "account_toggled": "Account {account} toggled (enabled={enabled})",
    "aimode_folwr_fallback": "folwr fetch error (saved summary) mtid={mtid}: {error}",
    "aimode_folwr_paused": "search/folwr hit {reason}; remaining threads saved as summaries",
    "aimode_schema_drift": "Skipped ListThreads entry with suspected schema drift",
    "app_started": "Multi-Platform Sync Hub started on {host}:{port}",
    "app_stopped": "Multi-Platform Sync Hub stopped",
    "auth_login_failed": "Login failed: incorrect password",
    "auth_login_ok": "Admin signed in",
    "auth_password_changed": "Admin password changed; other sessions revoked",
    "auth_setup_done": "Initial admin password configured and signed in",
    "backfill_finished_log": "AI Mode backfill finished: filled {filled}, failed {failed}, target {target}, rate_limited={rate_limited}",
    "backfill_item_failed": "Backfill failed for mtid={mtid}: {error}",
    "backfill_login_invalid": "Backfill aborted: login session invalid",
    "backfill_paused_challenge": "Backfill paused at {idx}/{total} due to {reason} ({filled} filled)",
    "backfill_rate_limited": "Backfill listing hit HTTP 429; stopped pagination",
    "backfill_started_log": "Started backfilling {account} replies ({pending} pending, delay {delay}s)",
    "backup_exported": "Full backup exported {file} (cookies={cookies}, exports={exports})",
    "backup_restored": "Backup restore completed: db={db}, cookies={cookies}, exports={exports}, rollback={rollback}",
    "remote_backup_config_updated": "Remote backup config updated (enabled={enabled}, bucket={bucket}, retain={retain}, interval_hours={interval_hours}, has_passphrase={has_passphrase})",
    "remote_backup_failed": "Remote backup failed ({error})",
    "remote_backup_ok": "Remote backup uploaded: {key} ({size} bytes, encrypted={encrypted}, pruned={pruned}, cookies={cookies}, exports={exports})",
    "remote_backup_pruned": "Pruned {pruned} old remote backup(s) (retain={retain})",
    "remote_backup_restore_failed": "Remote backup restore failed ({error})",
    "remote_backup_restored": "Remote backup restored from {key} (rollback={rollback})",
    "remote_backup_started": "Remote backup started (trigger={trigger})",
    "remote_backup_test_failed": "Remote backup connectivity test failed ({error})",
    "remote_backup_test_ok": "Remote backup connectivity test succeeded (bucket={bucket})",
    "blocklist_revoked": "Removed from blocklist [{platform}] {cid}",
    "cli_import_done": "Agent CLI import completed (device={device}): found={found} add={added} upd={updated} unch={unchanged} fail={failed}",
    "cli_ssh_pulled": "SSH pull completed for host={host}: {detail}",
    "cli_sync_failed": "Agent CLI account {account} [{platform}] sync failed: {error}",
    "cli_sync_finished": "Agent CLI account {account} [{platform}] ({source}) finished ({status}): added {added}, updated {updated}, unchanged {unchanged}, failed {failed}",
    "cookie_checked": "Account {account} cookie check result: {status}",
    "daemon_error": "Backfill daemon error: {detail}",
    "daemon_resume_failed": "Failed to auto-resume backfill daemon: {error}",
    "daemon_resumed": "Detected unfinished cooling backfill task; daemon auto-resumed",
    "export_import_done": "[{platform}] Data Export import complete: total {total}, added {added}, updated {updated}, skipped {skipped}, failed {failed}",
    "export_item_failed": "[{platform}] Failed to import conversation {cid}: {error}",
    "export_item_skipped": "[{platform}] Skipped malformed export item: {error}",
    "fetch_http_warn": "Fetching conversation {cid} returned HTTP {status}",
    "gh_authorized": "GitHub authorized for account {account} (login={login})",
    "gh_batch_deferred": "GitHub batch sync for {account}: {batch}/{pending} updated repo(s), {deferred} deferred",
    "gh_deepwiki_fallback": "DeepWiki MCP fallback for {repo}: {error}",
    "gh_private_excluded": "Excluded {count} private starred repo(s) for account {account}",
    "gh_repo_failed": "Failed syncing GitHub repo {repo}: {error}",
    "keepalive_alert_sent": "[{provider}] Accounts [{accounts}] invalid cookie alert sent (failures={failures}, rc_status={rc_status}, reason={reason}, has_psidrts={has_psidrts})",
    "keepalive_alert_suppressed": "[{provider}] Accounts [{accounts}] invalid cookie alert suppressed (already notified, failures={failures}, reason={reason}, has_psidrts={has_psidrts})",
    "keepalive_invalid_dbsc": "[{provider}] Accounts [{accounts}] DBSC device-bound cookie invalidated (cookies={cookies}, failures={failures}, rc_status={rc_status})",
    "keepalive_ok": "[{provider}] Accounts [{accounts}] keepalive succeeded (client={client}, rc_status={rc_status}, rotated={rotated}, psidts_rotated={psidts_rotated}, has_psidrts={has_psidrts}, reason={reason}, myaccount={myaccount_valid}, gemini={gemini_valid})",
    "keepalive_recovered": "[{provider}] Accounts [{accounts}] cookie keepalive recovered",
    "keepalive_rotate_error": "RotateCookies request error: {error}",
    "keepalive_session_dedup": "[{provider}] Deduplicated {file_count} cookie files sharing session fp={fingerprint} for [{accounts}]",
    "keepalive_warn": "[{provider}] Accounts [{accounts}] keepalive warning (status={status}, rc_status={rc_status}, psidts_rotated={psidts_rotated}, rotated={rotated}, myaccount={myaccount_valid}, myaccount_redirect={myaccount_redirect}, gemini={gemini_valid}, reason={reason}, has_psidrts={has_psidrts})",
    "notify_config_updated": "Telegram notification settings updated",
    "notify_error": "Telegram notification error ({event_type}): {error}",
    "notify_failed": "Telegram notification failed ({event_type}): {error}",
    "notify_sent": "Telegram notification sent ({event_type})",
    "probe_ok": "Account {account} [{platform}] probe succeeded (client={client})",
    "retrieval_config_updated": "Retrieval embedding config updated (provider={provider}, model={model}, dim={dim}, has_key={has_key})",
    "retrieval_api_key_cleared": "Retrieval embedding API key cleared (provider={provider})",
    "retrieval_embed_failed": "Retrieval embedding failed (provider={provider}, model={model}, code={code}): {error}",
    "retrieval_index_started": "Retrieval index job started (job_id={job_id}, mode={mode}, force={force})",
    "retrieval_index_finished": "Retrieval index job finished (job_id={job_id}, status={status}, docs={docs}, embedded={embedded}, skipped={skipped}, failed={failed}, deleted_docs={deleted_docs})",
    "retrieval_index_stopped": "Retrieval index job stopped (job_id={job_id}, processed_docs={processed_docs}, total_docs={total_docs})",
    "retrieval_index_stop_requested": "Retrieval index stop requested (job_id={job_id})",
    "retrieval_query_degraded": "Retrieval query degraded to FTS-only (code={code}): {error}",
    "retrieval_test_ok": "Retrieval embedding probe succeeded (provider={provider}, model={model}, dim={dim})",
    "retrieval_test_failed": "Retrieval embedding probe failed (provider={provider}, model={model}, code={code}): {error}",
    "schedule_account_updated": "Account [{platform}] {account} schedule updated: time={time}",
    "schedule_global_updated": "Global default schedule updated: enabled={enabled}, time={time}",
    "scheduler_error": "Scheduler error: {error}",
    "scheduler_started": "Scheduler & cookie keepalive started (per-account schedules enabled)",
    "scheduler_stopped": "Scheduler stopped",
    "scheduler_triggered": "Account {account} reached schedule {time}; triggering sync",
    "storage_exported": "Exported {count} files -> {file}",
    "storage_migrated": "Storage migration/repair completed (moved={moved}, repaired={repaired})",
    "storage_root_updated": "Storage root updated to: {path}",
    "sync_aborted": "Account {account} sync aborted manually ({done}/{total})",
    "sync_account_failed": "Account {account} sync failed [{category}]: {error}",
    "sync_account_finished": "Finished syncing [{platform}] account {account} ({status}): added {added}, updated {updated}, unchanged {unchanged}, failed {failed}, total {total}",
    "sync_account_started": "Started syncing [{platform}] account {account} (trigger={trigger}, run_id={run_id})",
    "sync_discovered": "Account {account} found {total} conversations; {pending} to check",
    "sync_early_stop": "Account {account} [{platform}] hit unchanged page; stopped pagination early",
    "sync_item_failed": "Account {account} failed to fetch conversation ({cid}): {error}",
    "sync_manual_requested": "Manual sync requested: {target}",
    "sync_retry": "{label} failed (attempt {attempt}/{max_attempts}, category={category}); retrying in {wait}s: {error}",
    "sync_skip_running": "A sync job is already running; skipped duplicate trigger",
    "sync_stop_requested": "Stop sync requested; will abort after current conversation",
    "sync_warning": "[{platform}] {detail}",
    "takeout_import_done": "[{platform}] Takeout import complete: total {total}, added {added}, skipped {skipped}, failed {failed}",
    "takeout_item_failed": "Takeout import failed for {cid}: {error}",
    "trash_batch_deleted": "Batch deleted {count} conversations (permanent={permanent})",
    "trash_danger_purge": "Bulk purge completed (scope={scope}, count={count}, blocklisted={blocklisted})",
    "trash_purged": "Permanently deleted conversation [{platform}] {title} ({cid})",
    "trash_restored": "Restored conversation from Trash [{platform}] {title} ({cid})",
    "trash_soft_deleted": "Moved conversation to Trash [{platform}] {title} ({cid})",
    "webdav_credentials_rotated": "Rotated WebDAV credentials for {account} (slug={slug})",
    "webdav_endpoint_created": "Created WebDAV endpoint {account} (slug={slug}, dir={dir})",
    "webdav_endpoint_deleted": "Deleted WebDAV endpoint {account} (slug={slug})",
    "webdav_endpoint_updated": "Updated WebDAV endpoint {account} (slug={slug})",
    "webdav_index_deferred": "WebDAV file saved but indexing deferred for {path}: {error}",
    "webdav_put_failed": "WebDAV PUT failed for {path}: {error}",
    "webdav_scan_done": "WebDAV scan finished for {account}: found={found} add={added} upd={updated} unch={unchanged} rm={removed}",
    "wf_account_created": "Web Fetch account created: name={name}, type={type}, enabled={enabled}",
    "wf_account_deleted": "Web Fetch account deleted: name={name}, type={type}",
    "wf_account_toggled": "Web Fetch account toggled: name={name}, enabled={enabled}",
    "wf_account_updated": "Web Fetch account updated: name={name}, type={type}, enabled={enabled}",
    "wf_accounts_reordered": "Web Fetch accounts reordered: count={count}",
    "wf_batch_done": "Web Fetch batch finished: total={total}, ok={ok}, failed={failed}",
    "wf_config_updated": "Web Fetch sync settings updated: min_chars={min_chars}, timeout={timeout}",
    "wf_migrated": "Web Fetch migrated ({mode}): accounts={count}, min_chars={min_chars}, timeout={timeout}",
}


def _format_en_log(event_code: str, event_params: dict[str, Any] | None, fallback: str) -> str:
    tpl = _EN_LOG_TEMPLATES.get(event_code)
    if not tpl:
        return fallback
    out = tpl
    for k, v in (event_params or {}).items():
        out = out.replace(f"{{{k}}}", str(v if v is not None else ""))
    return out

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
    en_message = _format_en_log(event_code, event_params, message)
    entry = {
        "timestamp": ts,
        "level": lvl,
        "source": source,
        "message": en_message,
        "event_code": event_code or "",
        "event_params": event_params or {},
    }
    with _mem_lock:
        _mem_logs.append(entry)

    log_fn = getattr(logger, lvl.lower(), logger.info)
    code_prefix = f"({event_code}) " if event_code else ""
    log_fn(f"[{source}] {code_prefix}{en_message}")

    try:
        from app.db import insert_log

        insert_log(ts, lvl, source, en_message, event_code=event_code, event_params=event_params)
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
