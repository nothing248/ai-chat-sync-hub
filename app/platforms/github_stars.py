"""GitHub Starred Repositories + DeepWiki MCP sync engine.

Supports:
1. In-app GitHub authorization via Personal Access Token (stored locally with 0o600).
2. Incremental polling of starred repositories via GitHub REST API.
3. Fetching Markdown wiki summaries via DeepWiki Streamable HTTP MCP
   (https://mcp.deepwiki.com/mcp), with graceful fallback to GitHub README.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import COOKIES_DIR, DEFAULT_STORAGE_ROOT, ensure_dirs
from app.db import get_all_settings, get_blocklisted_cids, get_conn
from app.logging_util import log_event

DEEPWIKI_MCP_URL = "https://mcp.deepwiki.com/mcp"
DEEPWIKI_WEB_BASE = "https://deepwiki.com"
GITHUB_API_BASE = "https://api.github.com"
GITHUB_DEVICE_CODE_URL = "https://github.com/login/device/code"
GITHUB_OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
DEFAULT_BATCH_SIZE = 25
DEFAULT_ITEM_DELAY = 1.0
DEFAULT_BATCH_PAUSE = 1.5


async def _interruptible_sleep(seconds: float, sync_state: dict[str, Any] | None = None, step: float = 0.2) -> bool:
    """Sleep for `seconds`, pausing while `paused` is True and returning True immediately on `stop_requested`."""
    if sync_state and sync_state.get("stop_requested"):
        return True
    while sync_state and sync_state.get("paused") and not sync_state.get("stop_requested"):
        await asyncio.sleep(step)
    if sync_state and sync_state.get("stop_requested"):
        return True
    if seconds <= 0:
        return bool(sync_state and sync_state.get("stop_requested"))
    remaining = float(seconds)
    while remaining > 0:
        if sync_state and sync_state.get("stop_requested"):
            return True
        if sync_state and sync_state.get("paused"):
            await asyncio.sleep(step)
            continue
        chunk = min(step, remaining)
        await asyncio.sleep(chunk)
        remaining -= chunk
    return bool(sync_state and sync_state.get("stop_requested"))


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_iso_ts(value: str | None) -> float:
    raw = (value or "").strip()
    if not raw:
        return 0.0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _mask_token(token: str) -> str:
    t = (token or "").strip()
    if not t:
        return ""
    if len(t) <= 8:
        return "*" * len(t)
    return f"{t[:4]}****{t[-4:]}"


def _safe_slug(text: str, fallback: str = "repo") -> str:
    s = re.sub(r"[^\w\-]+", "-", (text or "").strip())
    s = re.sub(r"-+", "-", s).strip("-_ ")
    return s[:60] if s else fallback


def _repo_cid(full_name: str) -> str:
    return f"gh_{full_name.strip().lower()}"


def _short_hash(full_name: str) -> str:
    return hashlib.sha256(full_name.strip().lower().encode("utf-8")).hexdigest()[:8]


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token.strip()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ai-sync-hub/0.3.0",
    }


def load_github_credentials(cookie_path: str | None) -> dict[str, Any]:
    if not cookie_path:
        return {}
    p = Path(cookie_path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_github_credentials(
    account_id: int,
    account_name: str,
    token: str,
    user_info: dict[str, Any],
    *,
    auth_mode: str = "pat",
) -> Path:
    ensure_dirs()
    COOKIES_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(COOKIES_DIR, 0o700)
    except OSError:
        pass
    target = COOKIES_DIR / f"github_{_safe_slug(account_name)}_{account_id}.json"
    payload = {
        "provider": "github",
        "auth_mode": auth_mode,
        "token": token.strip(),
        "login": user_info.get("login", ""),
        "name": user_info.get("name") or "",
        "updated_at": _utc_now(),
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


async def start_github_device_oauth(client_id: str, scope: str = "read:user") -> dict[str, Any]:
    cid = (client_id or "").strip()
    if not cid:
        return {
            "ok": False,
            "message_code": "gh_oauth_client_id_missing",
            "message": "GitHub OAuth Client ID is required",
        }
    async with httpx.AsyncClient(timeout=20) as hc:
        r = await hc.post(
            GITHUB_DEVICE_CODE_URL,
            headers={"Accept": "application/json"},
            data={"client_id": cid, "scope": scope},
        )
    if r.status_code != 200:
        return {
            "ok": False,
            "message_code": "gh_oauth_device_failed",
            "message_params": {"status": r.status_code},
            "message": f"GitHub Device Flow start failed (HTTP {r.status_code})",
        }
    data = r.json()
    if "error" in data:
        return {
            "ok": False,
            "message_code": "gh_oauth_device_failed",
            "message_params": {"status": data.get("error")},
            "message": data.get("error_description") or data.get("error"),
        }
    return {
        "ok": True,
        "device_code": data.get("device_code", ""),
        "user_code": data.get("user_code", ""),
        "verification_uri": data.get("verification_uri", "https://github.com/login/device"),
        "expires_in": data.get("expires_in", 900),
        "interval": data.get("interval", 5),
    }


async def poll_github_device_oauth(client_id: str, device_code: str) -> dict[str, Any]:
    cid = (client_id or "").strip()
    dcode = (device_code or "").strip()
    if not cid or not dcode:
        return {
            "status": "error",
            "message_code": "gh_oauth_client_id_missing",
            "message": "Client ID and device_code are required",
        }
    async with httpx.AsyncClient(timeout=20) as hc:
        r = await hc.post(
            GITHUB_OAUTH_TOKEN_URL,
            headers={"Accept": "application/json"},
            data={
                "client_id": cid,
                "device_code": dcode,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
    if r.status_code != 200:
        return {
            "status": "error",
            "message_code": "gh_oauth_device_failed",
            "message_params": {"status": r.status_code},
            "message": f"OAuth token poll failed (HTTP {r.status_code})",
        }
    data = r.json()
    if data.get("access_token"):
        return {"status": "authorized", "access_token": data["access_token"]}
    err = data.get("error", "")
    if err in ("authorization_pending", "slow_down"):
        return {"status": "pending", "error": err, "message_code": "gh_oauth_pending", "message": "Waiting for GitHub authorization"}
    return {
        "status": "error",
        "error": err,
        "message_code": "gh_oauth_device_failed",
        "message_params": {"status": err or "unknown"},
        "message": data.get("error_description") or err or "OAuth failed",
    }


async def verify_github_token(token: str) -> dict[str, Any]:
    tok = (token or "").strip()
    if not tok:
        return {
            "valid": False,
            "status": "missing",
            "message": "GitHub token is empty",
            "message_code": "gh_token_missing",
            "message_params": {},
        }
    try:
        async with httpx.AsyncClient(timeout=20) as hc:
            r = await hc.get(f"{GITHUB_API_BASE}/user", headers=_github_headers(tok))
        if r.status_code == 200:
            user = r.json()
            login = user.get("login", "")
            return {
                "valid": True,
                "status": "valid",
                "user": user,
                "login": login,
                "token_masked": _mask_token(tok),
                "message": f"GitHub token valid (user: {login})",
                "message_code": "gh_token_valid",
                "message_params": {"login": login},
            }
        if r.status_code in (401, 403):
            return {
                "valid": False,
                "status": "invalid",
                "message": f"GitHub token invalid or expired (HTTP {r.status_code})",
                "message_code": "gh_token_invalid",
                "message_params": {"status": r.status_code},
            }
        return {
            "valid": False,
            "status": "error",
            "message": f"GitHub verification returned HTTP {r.status_code}",
            "message_code": "gh_token_check_error",
            "message_params": {"status": r.status_code},
        }
    except Exception as exc:
        return {
            "valid": False,
            "status": "error",
            "message": f"GitHub verification error: {exc}",
            "message_code": "gh_token_check_error",
            "message_params": {"error": str(exc)},
        }


async def check_github_account(cookie_path: str | None) -> dict[str, Any]:
    creds = load_github_credentials(cookie_path)
    tok = creds.get("token", "")
    if not tok:
        return {
            "valid": False,
            "status": "missing",
            "message": "GitHub token not configured",
            "message_code": "gh_token_missing",
            "message_params": {},
        }
    return await verify_github_token(tok)


async def fetch_starred_repos(token: str, max_pages: int = 10) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=30) as hc:
        for page in range(1, max_pages + 1):
            r = await hc.get(
                f"{GITHUB_API_BASE}/user/starred",
                params={"per_page": 100, "page": page, "sort": "updated", "direction": "desc"},
                headers=_github_headers(token),
            )
            if r.status_code in (401, 403):
                raise RuntimeError(f"GitHub API unauthorized (HTTP {r.status_code})")
            if r.status_code != 200:
                raise RuntimeError(f"GitHub starred API HTTP {r.status_code}")
            batch = r.json()
            if not isinstance(batch, list) or not batch:
                break
            repos.extend(batch)
            if len(batch) < 100:
                break
    return repos


def _parse_mcp_sse_result(text: str) -> dict[str, Any]:
    """Parse Streamable HTTP SSE or plain JSON response from DeepWiki MCP."""
    s = (text or "").strip()
    if s.startswith("{"):
        return json.loads(s)
    for line in s.splitlines():
        if line.startswith("data: "):
            try:
                return json.loads(line[6:].strip())
            except Exception:
                continue
    return {}


async def _call_deepwiki_tool(client: httpx.AsyncClient, tool_name: str, arguments: dict[str, Any]) -> str:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    resp = await client.post(DEEPWIKI_MCP_URL, headers=headers, json=payload)
    if resp.status_code != 200:
        raise RuntimeError(f"DeepWiki MCP HTTP {resp.status_code}")
    data = _parse_mcp_sse_result(resp.text)
    if "error" in data:
        raise RuntimeError(str(data["error"]))
    result = data.get("result") or {}
    if result.get("isError"):
        raise RuntimeError("DeepWiki MCP tool error")
    content = result.get("content") or []
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            txt = item.get("text") or ""
            if txt.strip():
                parts.append(txt.strip())
    if parts:
        return "\n\n".join(parts)
    sc = result.get("structuredContent") or {}
    if isinstance(sc, dict) and isinstance(sc.get("result"), str):
        return sc["result"].strip()
    return ""


def _count_structure_pages(structure: str) -> int:
    """Count page entries listed by DeepWiki read_wiki_structure."""
    return sum(1 for line in (structure or "").splitlines() if line.strip().startswith("- "))


def _count_content_pages(contents: str) -> int:
    """Count '# Page:' sections returned by DeepWiki read_wiki_contents."""
    return len(re.findall(r"^#\s*Page:\s*.+$", contents or "", flags=re.M))


async def fetch_deepwiki_summary(full_name: str, token: str | None = None) -> tuple[str, str]:
    """Fetch full repository wiki from DeepWiki MCP without truncation; fallback to GitHub README."""
    timeout = httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=30.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as hc:
            structure = await _call_deepwiki_tool(hc, "read_wiki_structure", {"repoName": full_name})
            summary = ""
            if structure and "not found" not in structure.lower() and "no documentation" not in structure.lower():
                try:
                    contents = await _call_deepwiki_tool(hc, "read_wiki_contents", {"repoName": full_name})
                    if contents:
                        summary = contents
                except Exception as exc:
                    log_event(
                        "WARNING",
                        "github",
                        f"DeepWiki MCP read_wiki_contents fallback for {full_name}: {exc}",
                        event_code="gh_deepwiki_fallback",
                        event_params={"repo": full_name, "error": str(exc)[:180]},
                    )
                    summary = ""
                if summary:
                    return f"### Wiki Structure\n\n{structure}\n\n### DeepWiki Summary\n\n{summary}", "deepwiki"
                return f"### Wiki Structure\n\n{structure}", "deepwiki_structure"
    except Exception as exc:
        log_event(
            "WARNING",
            "github",
            f"DeepWiki MCP fetch fallback for {full_name}: {exc}",
            event_code="gh_deepwiki_fallback",
            event_params={"repo": full_name, "error": str(exc)[:180]},
        )

    # Graceful fallback: GitHub README raw markdown (full, untruncated)
    if token:
        try:
            async with httpx.AsyncClient(timeout=30) as hc:
                r = await hc.get(
                    f"{GITHUB_API_BASE}/repos/{full_name}/readme",
                    headers={**_github_headers(token), "Accept": "application/vnd.github.raw+json"},
                )
                if r.status_code == 200 and r.text.strip():
                    return r.text.strip(), "github_readme"
        except Exception:
            pass
    return "", "metadata_only"


def _render_repo_markdown(
    repo: dict[str, Any],
    wiki_md: str,
    wiki_source: str,
    synced_at: str,
    *,
    deepwiki_indexed: bool,
    deepwiki_url: str,
) -> str:
    full_name = repo.get("full_name", "")
    desc = repo.get("description") or ""
    url = repo.get("html_url") or f"https://github.com/{full_name}"
    lang = repo.get("language") or "Unknown"
    stars = repo.get("stargazers_count") or 0
    forks = repo.get("forks_count") or 0
    pushed_at = (repo.get("pushed_at") or repo.get("updated_at") or "")[:19].replace("T", " ")
    topics = repo.get("topics") or []

    lines = [
        "---",
        "platform: github",
        f"repo: {full_name}",
        f"url: {url}",
        f"deepwiki_url: {deepwiki_url}",
        f"deepwiki_indexed: {'true' if deepwiki_indexed else 'false'}",
        f"language: {lang}",
        f"stars: {stars}",
        f"forks: {forks}",
        f"pushed_at: {pushed_at}",
        f"summary_source: {wiki_source}",
        f"synced_at: {synced_at}",
        "---",
        "",
        f"# {full_name}",
        "",
        f"- **Repository**: [{full_name}]({url})",
        f"- **DeepWiki**: [{deepwiki_url}]({deepwiki_url}) ({'indexed' if deepwiki_indexed else 'not indexed - open link to trigger manual indexing'})",
        f"- **Stars**: {stars} | **Forks**: {forks} | **Language**: {lang}",
        f"- **Last Pushed**: {pushed_at or '-'}",
        f"- **Summary Source**: `{wiki_source}`",
    ]
    if topics:
        lines.append(f"- **Topics**: {', '.join(str(t) for t in topics[:12])}")
    if desc:
        lines.extend(["", "## Description", "", desc])
    lines.extend(["", "## DeepWiki / Summary", ""])
    if wiki_md:
        lines.append(wiki_md)
    else:
        lines.append(f"_Not indexed on DeepWiki yet. [Open DeepWiki to index manually]({deepwiki_url})._")
    return "\n".join(lines) + "\n"


async def sync_github_account(
    account_row: dict[str, Any],
    *,
    trigger_type: str = "manual",
    max_items: int | None = None,
    sync_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    account_id = int(account_row["id"])
    account_name = str(account_row["name"])
    creds = load_github_credentials(account_row.get("cookie_path"))
    token = creds.get("token", "")
    started_at = _utc_now()

    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at)
               VALUES ('github', ?, ?, ?, 'running', ?)""",
            (account_id, account_name, trigger_type, started_at),
        )
        run_id = int(cur.lastrowid)

    log_event(
        "INFO",
        "github",
        f"Started syncing GitHub account {account_name} (trigger={trigger_type}, run_id={run_id})",
        event_code="sync_account_started",
        event_params={"platform": "github", "account": account_name, "trigger": trigger_type, "run_id": run_id},
    )

    if not token:
        err_msg = "GitHub token not configured"
        with get_conn() as conn:
            conn.execute(
                "UPDATE sync_runs SET status='failed', finished_at=?, error_category='missing_cookie', error_message=? WHERE id=?",
                (_utc_now(), err_msg, run_id),
            )
            conn.execute(
                "UPDATE accounts SET cookie_status='missing', cookie_message=?, cookie_checked_at=? WHERE id=?",
                (err_msg, _utc_now(), account_id),
            )
        log_event(
            "ERROR",
            "github",
            f"GitHub account {account_name} sync failed [missing_cookie]: {err_msg}",
            event_code="sync_account_failed",
            event_params={"account": account_name, "category": "missing_cookie", "error": err_msg},
        )
        return {"ok": False, "platform": "github", "status": "failed", "error_message": err_msg}

    total_found = 0
    added = 0
    updated = 0
    unchanged = 0
    failed = 0
    batches_total = 0
    batches_done = 0
    processed = 0
    stopped = False
    status = "success"
    error_message = ""
    error_category = ""

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    out_dir = storage_root / "github" / _safe_slug(account_name)
    out_dir.mkdir(parents=True, exist_ok=True)
    deleted_cids = get_blocklisted_cids("github", account_id)

    try:
        all_repos = await fetch_starred_repos(token)
        # 严格排除私有仓库，绝不向外部 DeepWiki MCP 发送任何私有仓库信息
        public_repos = [r for r in all_repos if not r.get("private")]
        skipped_private = len(all_repos) - len(public_repos)
        total_found = len(public_repos)
        if skipped_private > 0:
            log_event(
                "INFO",
                "github",
                f"Excluded {skipped_private} private starred repo(s) for account {account_name}",
                event_code="gh_private_excluded",
                event_params={"account": account_name, "count": skipped_private},
            )

        with get_conn() as conn:
            existing_rows = conn.execute(
                "SELECT id, cid, remote_timestamp, file_path, extra_meta FROM conversations WHERE account_id = ? AND platform = 'github'",
                (account_id,),
            ).fetchall()
        existing = {r["cid"]: dict(r) for r in existing_rows}

        # 仅对新增或 pushed_at 有更新的公开仓库计入待处理队列（有更新才更新）
        to_fetch: list[tuple[dict[str, Any], dict[str, Any] | None, str, str, float, str]] = []
        for repo in public_repos:
            full_name = repo.get("full_name") or ""
            if not full_name:
                continue
            cid = _repo_cid(full_name)
            if cid.lower() in deleted_cids:
                unchanged += 1
                continue
            raw_pushed = repo.get("pushed_at") or repo.get("updated_at") or ""
            pushed_at = raw_pushed[:19].replace("T", " ")
            remote_ts = _parse_iso_ts(raw_pushed)
            conv_date = pushed_at[:10] if pushed_at else _utc_now()[:10]
            prev = existing.get(cid)
            if prev and prev.get("file_path") and Path(prev["file_path"]).exists():
                prev_ts = prev.get("remote_timestamp")
                same_ts = False
                if isinstance(prev_ts, (int, float)) and remote_ts > 0:
                    same_ts = abs(float(prev_ts) - remote_ts) <= 1e-6
                elif prev_ts == pushed_at:
                    same_ts = True
                prev_meta: dict[str, Any] = {}
                try:
                    raw_meta = prev.get("extra_meta")
                    if isinstance(raw_meta, str) and raw_meta.strip():
                        parsed_meta = json.loads(raw_meta)
                        if isinstance(parsed_meta, dict):
                            prev_meta = parsed_meta
                except Exception:
                    prev_meta = {}
                # 若旧记录是之前截断版 DeepWiki 摘要（未标记 deepwiki_full=true），自动重新拉取补全
                needs_backfill = (
                    prev_meta.get("summary_source") in ("deepwiki", "deepwiki_structure")
                    and prev_meta.get("deepwiki_full") is not True
                )
                if same_ts and not needs_backfill:
                    unchanged += 1
                    continue
            to_fetch.append((repo, prev, cid, pushed_at, remote_ts, conv_date))

        total_targets = to_fetch[:max_items] if (max_items and max_items > 0) else to_fetch
        total_to_process = len(total_targets)
        batches = [
            total_targets[i : i + DEFAULT_BATCH_SIZE]
            for i in range(0, total_to_process, DEFAULT_BATCH_SIZE)
        ]
        total_batches = len(batches)
        batches_total = total_batches
        batches_done = 0
        processed = 0
        stopped = False

        if sync_state is not None:
            sync_state["current_account"] = f"{account_name} (github)"
            sync_state["current_progress"] = 0
            sync_state["current_total"] = total_to_process
            sync_state["batch_current"] = 0
            sync_state["batch_total"] = total_batches
            if total_to_process > 0:
                sync_state["last_message_code"] = "gh_batch_progress"
                sync_state["last_message_params"] = {
                    "batch": 1,
                    "total_batches": total_batches,
                    "done": 0,
                    "total": total_to_process,
                    "repo": total_targets[0][0].get("full_name") or "",
                }
                sync_state["last_message"] = (
                    f"GitHub batch 1/{total_batches} (0/{total_to_process}): starting"
                )

        with get_conn() as conn:
            conn.execute(
                "UPDATE sync_runs SET total_found=?, unchanged_count=? WHERE id=?",
                (total_found, unchanged, run_id),
            )

        if total_batches > 1:
            log_event(
                "INFO",
                "github",
                f"GitHub continuous batch sync started for {account_name}: {total_to_process} repo(s) in {total_batches} batch(es) of {DEFAULT_BATCH_SIZE}",
                event_code="gh_batch_started",
                event_params={
                    "account": account_name,
                    "total": total_to_process,
                    "batch": 1,
                    "total_batches": total_batches,
                    "batch_size": DEFAULT_BATCH_SIZE,
                },
            )

        for batch_idx, batch in enumerate(batches, 1):
            if await _interruptible_sleep(0, sync_state):
                stopped = True
                break
            batch_added = 0
            batch_updated = 0
            batch_failed = 0
            log_event(
                "INFO",
                "github",
                f"GitHub batch {batch_idx}/{total_batches} started for {account_name} ({len(batch)} repo(s))",
                event_code="gh_batch_started",
                event_params={
                    "account": account_name,
                    "total": total_to_process,
                    "batch": batch_idx,
                    "total_batches": total_batches,
                    "batch_size": len(batch),
                },
            )

            for repo, prev, cid, pushed_at, remote_ts, conv_date in batch:
                if await _interruptible_sleep(0, sync_state):
                    stopped = True
                    break
                processed += 1
                full_name = repo.get("full_name") or ""
                deepwiki_url = f"{DEEPWIKI_WEB_BASE}/{full_name}"

                if sync_state is not None:
                    sync_state["current_progress"] = processed
                    sync_state["current_total"] = total_to_process
                    sync_state["batch_current"] = batch_idx
                    sync_state["batch_total"] = total_batches
                    sync_state["last_message_code"] = "gh_batch_progress"
                    sync_state["last_message_params"] = {
                        "batch": batch_idx,
                        "total_batches": total_batches,
                        "done": processed,
                        "total": total_to_process,
                        "repo": full_name,
                    }
                    sync_state["last_message"] = (
                        f"GitHub batch {batch_idx}/{total_batches} ({processed}/{total_to_process}): {full_name}"
                    )

                try:
                    wiki_md, wiki_source = await fetch_deepwiki_summary(full_name, token=token)
                    deepwiki_indexed = wiki_source in ("deepwiki", "deepwiki_structure")
                    wiki_pages_expected = _count_structure_pages(wiki_md.split("### DeepWiki Summary")[0]) if deepwiki_indexed else 0
                    wiki_pages_actual = _count_content_pages(wiki_md) if wiki_source == "deepwiki" else 0
                    deepwiki_full = (
                        wiki_source == "deepwiki"
                        and (wiki_pages_expected == 0 or wiki_pages_actual >= wiki_pages_expected)
                    )
                    now_ts = _utc_now()
                    md = _render_repo_markdown(
                        repo,
                        wiki_md,
                        wiki_source,
                        now_ts,
                        deepwiki_indexed=deepwiki_indexed,
                        deepwiki_url=deepwiki_url,
                    )
                    fname = f"{conv_date}_{_safe_slug(full_name.replace('/', '_'))}_{_short_hash(full_name)}.md"
                    fpath = out_dir / fname
                    fpath.write_text(md, encoding="utf-8")

                    content_hash = hashlib.sha256(md.encode("utf-8")).hexdigest()[:16]
                    meta = {
                        "repo": full_name,
                        "url": repo.get("html_url") or "",
                        "deepwiki_url": deepwiki_url,
                        "deepwiki_indexed": deepwiki_indexed,
                        "deepwiki_full": deepwiki_full,
                        "wiki_pages_expected": wiki_pages_expected,
                        "wiki_pages_actual": wiki_pages_actual,
                        "content_chars": len(wiki_md),
                        "stars": repo.get("stargazers_count") or 0,
                        "forks": repo.get("forks_count") or 0,
                        "language": repo.get("language") or "",
                        "pushed_at": pushed_at,
                        "summary_source": wiki_source,
                        "content_hash": content_hash,
                        "has_model_reply": deepwiki_indexed,
                    }
                    title = full_name
                    with get_conn() as conn:
                        if prev:
                            conn.execute(
                                """UPDATE conversations
                                   SET title=?, conv_date=?, remote_timestamp=?, turn_count=?, file_path=?,
                                       change_status='updated', last_synced_at=?, extra_meta=?, deleted_at=''
                                   WHERE id=?""",
                                (
                                    title,
                                    conv_date,
                                    remote_ts,
                                    1,
                                    str(fpath),
                                    now_ts,
                                    json.dumps(meta, ensure_ascii=False),
                                    prev["id"],
                                ),
                            )
                            updated += 1
                            batch_updated += 1
                        else:
                            conn.execute(
                                """INSERT INTO conversations
                                   (platform, account_id, cid, title, is_pinned, remote_timestamp, conv_date,
                                    file_path, turn_count, change_status, extra_meta, first_synced_at, last_synced_at)
                                   VALUES ('github', ?, ?, ?, 0, ?, ?, ?, 1, 'new', ?, ?, ?)""",
                                (
                                    account_id,
                                    cid,
                                    title,
                                    remote_ts,
                                    conv_date,
                                    str(fpath),
                                    json.dumps(meta, ensure_ascii=False),
                                    now_ts,
                                    now_ts,
                                ),
                            )
                            added += 1
                            batch_added += 1
                except Exception as exc:
                    failed += 1
                    batch_failed += 1
                    log_event(
                        "WARNING",
                        "github",
                        f"Failed syncing repo {full_name}: {exc}",
                        event_code="gh_repo_failed",
                        event_params={"repo": full_name, "error": str(exc)[:180]},
                    )

                if await _interruptible_sleep(DEFAULT_ITEM_DELAY, sync_state):
                    stopped = True
                    break

            batches_done = batch_idx
            with get_conn() as conn:
                conn.execute(
                    """UPDATE sync_runs
                       SET total_found=?, added_count=?, updated_count=?, unchanged_count=?, failed_count=?
                       WHERE id=?""",
                    (total_found, added, updated, unchanged, failed, run_id),
                )
            log_event(
                "INFO",
                "github",
                f"GitHub batch {batch_idx}/{total_batches} finished for {account_name}: added {batch_added}, updated {batch_updated}, failed {batch_failed}, progress {processed}/{total_to_process}",
                event_code="gh_batch_finished",
                event_params={
                    "account": account_name,
                    "batch": batch_idx,
                    "total_batches": total_batches,
                    "added": batch_added,
                    "updated": batch_updated,
                    "failed": batch_failed,
                    "done": processed,
                    "total": total_to_process,
                },
            )
            if stopped:
                break
            if batch_idx < total_batches:
                if await _interruptible_sleep(DEFAULT_BATCH_PAUSE, sync_state):
                    stopped = True
                    break

        if stopped:
            status = "partial"
            error_category = "stopped_by_user"
            error_message = (
                f"Stopped by user at {processed}/{total_to_process} "
                f"(batch {batches_done}/{total_batches})"
            )
            if sync_state is not None:
                sync_state["last_message_code"] = "gh_sync_stopped"
                sync_state["last_message_params"] = {
                    "done": processed,
                    "total": total_to_process,
                    "batch": batches_done,
                    "total_batches": total_batches,
                }
                sync_state["last_message"] = error_message
            log_event(
                "WARNING",
                "github",
                f"GitHub sync stopped for {account_name}: {error_message}",
                event_code="gh_sync_stopped",
                event_params={
                    "account": account_name,
                    "done": processed,
                    "total": total_to_process,
                    "batch": batches_done,
                    "total_batches": total_batches,
                },
            )
        elif failed and (added or updated or unchanged):
            status = "partial"
        elif failed and not (added or updated or unchanged):
            status = "failed"
    except Exception as exc:
        status = "failed"
        error_category = "network_timeout"
        error_message = str(exc)
        log_event(
            "ERROR",
            "github",
            f"GitHub account {account_name} sync failed: {error_message}",
            event_code="sync_account_failed",
            event_params={"account": account_name, "category": error_category, "error": error_message[:180]},
        )

    finished_at = _utc_now()
    with get_conn() as conn:
        conn.execute(
            """UPDATE sync_runs
               SET status=?, finished_at=?, total_found=?, added_count=?, updated_count=?,
                   unchanged_count=?, failed_count=?, error_category=?, error_message=?
               WHERE id=?""",
            (status, finished_at, total_found, added, updated, unchanged, failed, error_category, error_message, run_id),
        )
        conn.execute(
            "UPDATE accounts SET last_sync_at=?, last_sync_status=? WHERE id=?",
            (finished_at, status, account_id),
        )

    log_event(
        "INFO" if status == "success" else "WARNING",
        "github",
        f"Finished syncing [github] account {account_name} ({status}): added {added}, updated {updated}, unchanged {unchanged}, failed {failed}, total {total_found}",
        event_code="sync_account_finished",
        event_params={
            "platform": "github",
            "account": account_name,
            "status": status,
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "failed": failed,
            "total": total_found,
        },
    )
    return {
        "ok": status in ("success", "partial"),
        "platform": "github",
        "run_id": run_id,
        "account_id": account_id,
        "account_name": account_name,
        "status": status,
        "total_found": total_found,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "failed": failed,
        "processed": processed,
        "batches_total": batches_total,
        "batches_done": batches_done,
        "stopped": stopped,
        "error_message": error_message,
    }
