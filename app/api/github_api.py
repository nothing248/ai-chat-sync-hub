"""GitHub Stars & DeepWiki MCP API endpoints (PAT + OAuth Device Flow)."""
from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import get_conn
from app.logging_util import log_event
from app.platforms.github_stars import (
    DEEPWIKI_WEB_BASE,
    _mask_token,
    _utc_now,
    check_github_account,
    fetch_starred_repos,
    load_github_credentials,
    poll_github_device_oauth,
    save_github_credentials,
    start_github_device_oauth,
    verify_github_token,
)

router = APIRouter(prefix="/api/github", tags=["github"])


class GitHubAuthRequest(BaseModel):
    token: str
    account_id: int | None = None


class GitHubOAuthStartRequest(BaseModel):
    client_id: str = ""


class GitHubOAuthPollRequest(BaseModel):
    client_id: str = ""
    device_code: str


def _get_github_account(account_id: int) -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": "account_not_found", "message": "Account not found"})
    d = dict(row)
    if (d.get("platform") or "") != "github":
        raise HTTPException(status_code=400, detail={"code": "not_github_account", "message": "Account is not a GitHub source"})
    return d


def _ensure_github_account(login: str, account_id: int | None = None) -> tuple[dict, bool]:
    """Find specified account, match existing GitHub account by login, or auto-create one."""
    if account_id:
        return _get_github_account(account_id), False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE platform = 'github' AND (name = ? OR email = ?) ORDER BY id ASC LIMIT 1",
            (login, login),
        ).fetchone()
        if row:
            return dict(row), False
        now_ts = _utc_now()
        # 避免与其它平台已有同名账号触发 UNIQUE 冲突
        candidate_name = login
        exists_same = conn.execute("SELECT 1 FROM accounts WHERE name = ?", (candidate_name,)).fetchone()
        if exists_same:
            candidate_name = f"github-{login}"
        cur = conn.execute(
            """INSERT INTO accounts (name, email, platform, enabled, cookie_status, created_at, updated_at)
               VALUES (?, ?, 'github', 1, 'missing', ?, ?)""",
            (candidate_name, login, now_ts, now_ts),
        )
        new_id = int(cur.lastrowid)
        created_row = conn.execute("SELECT * FROM accounts WHERE id = ?", (new_id,)).fetchone()
        return dict(created_row), True


@router.post("/auth")
async def authorize_github_auto(payload: GitHubAuthRequest):
    """Authorize via PAT without requiring a pre-selected account (auto-match or create)."""
    token = payload.token.strip()
    ver = await verify_github_token(token)
    if not ver.get("valid"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": ver.get("message_code", "gh_token_invalid"),
                "message": ver.get("message", "Invalid GitHub token"),
                "params": ver.get("message_params", {}),
            },
        )
    user = ver.get("user") or {}
    login = user.get("login", "") or "github-user"
    acc, created = _ensure_github_account(login, account_id=payload.account_id)
    target = save_github_credentials(int(acc["id"]), acc["name"], token, user, auth_mode="pat")
    now_ts = _utc_now()
    with get_conn() as conn:
        conn.execute(
            """UPDATE accounts
               SET cookie_path=?, cookie_count=1, cookie_status='valid',
                   cookie_message=?, cookie_checked_at=?, email=COALESCE(NULLIF(email, ''), ?),
                   updated_at=?
               WHERE id=?""",
            (str(target), f"GitHub PAT valid ({login})", now_ts, login, now_ts, acc["id"]),
        )
    log_event(
        "INFO",
        "github",
        f"GitHub authorized for account {acc['name']} (login={login})",
        event_code="gh_authorized",
        event_params={"account": acc["name"], "login": login},
    )
    msg_code = "gh_auth_created" if created else "gh_auth_saved"
    return {
        "ok": True,
        "created": created,
        "account_id": int(acc["id"]),
        "account_name": acc["name"],
        "auth_mode": "pat",
        "login": login,
        "token_masked": _mask_token(token),
        "message_code": msg_code,
        "message_params": {"login": login},
        "message": f"GitHub authorized ({login})",
    }


@router.get("/accounts/{account_id}/auth")
def get_github_auth(account_id: int):
    acc = _get_github_account(account_id)
    creds = load_github_credentials(acc.get("cookie_path"))
    token = creds.get("token", "")
    return {
        "configured": bool(token),
        "auth_mode": creds.get("auth_mode", "pat") if token else "",
        "login": creds.get("login", ""),
        "name": creds.get("name", ""),
        "token_masked": _mask_token(token),
        "updated_at": creds.get("updated_at", ""),
        "status": acc.get("cookie_status", "missing"),
        "default_oauth_client_id_configured": bool(os.getenv("GSD_GITHUB_OAUTH_CLIENT_ID", "").strip()),
    }


@router.post("/accounts/{account_id}/auth")
async def set_github_auth(account_id: int, payload: GitHubAuthRequest):
    acc = _get_github_account(account_id)
    token = payload.token.strip()
    ver = await verify_github_token(token)
    if not ver.get("valid"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": ver.get("message_code", "gh_token_invalid"),
                "message": ver.get("message", "Invalid GitHub token"),
                "params": ver.get("message_params", {}),
            },
        )
    user = ver.get("user") or {}
    login = user.get("login", "")
    target = save_github_credentials(account_id, acc["name"], token, user, auth_mode="pat")
    now_ts = _utc_now()
    with get_conn() as conn:
        conn.execute(
            """UPDATE accounts
               SET cookie_path=?, cookie_count=1, cookie_status='valid',
                   cookie_message=?, cookie_checked_at=?, email=COALESCE(NULLIF(email, ''), ?)
               WHERE id=?""",
            (str(target), f"GitHub PAT valid ({login})", now_ts, login, account_id),
        )
    log_event(
        "INFO",
        "github",
        f"GitHub authorized for account {acc['name']} (login={login})",
        event_code="gh_authorized",
        event_params={"account": acc["name"], "login": login},
    )
    return {
        "ok": True,
        "auth_mode": "pat",
        "login": login,
        "token_masked": _mask_token(token),
        "message_code": "gh_auth_saved",
        "message_params": {"login": login},
        "message": f"GitHub authorized ({login})",
    }


@router.post("/accounts/{account_id}/oauth/start")
async def start_github_oauth(account_id: int, payload: GitHubOAuthStartRequest):
    _get_github_account(account_id)
    client_id = (payload.client_id or os.getenv("GSD_GITHUB_OAUTH_CLIENT_ID", "")).strip()
    res = await start_github_device_oauth(client_id)
    if not res.get("ok"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": res.get("message_code", "gh_oauth_device_failed"),
                "message": res.get("message", "OAuth Device Flow failed"),
                "params": res.get("message_params", {}),
            },
        )
    return res


@router.post("/accounts/{account_id}/oauth/poll")
async def poll_github_oauth(account_id: int, payload: GitHubOAuthPollRequest):
    acc = _get_github_account(account_id)
    client_id = (payload.client_id or os.getenv("GSD_GITHUB_OAUTH_CLIENT_ID", "")).strip()
    res = await poll_github_device_oauth(client_id, payload.device_code)
    if res.get("status") == "pending":
        return {"ok": True, "status": "pending", "message_code": "gh_oauth_pending", "message": "Waiting for authorization"}
    if res.get("status") != "authorized":
        raise HTTPException(
            status_code=400,
            detail={
                "code": res.get("message_code", "gh_oauth_device_failed"),
                "message": res.get("message", "OAuth authorization failed"),
                "params": res.get("message_params", {}),
            },
        )
    token = res["access_token"]
    ver = await verify_github_token(token)
    if not ver.get("valid"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": ver.get("message_code", "gh_token_invalid"),
                "message": ver.get("message", "Invalid OAuth token"),
                "params": ver.get("message_params", {}),
            },
        )
    user = ver.get("user") or {}
    login = user.get("login", "")
    target = save_github_credentials(account_id, acc["name"], token, user, auth_mode="oauth")
    now_ts = _utc_now()
    with get_conn() as conn:
        conn.execute(
            """UPDATE accounts
               SET cookie_path=?, cookie_count=1, cookie_status='valid',
                   cookie_message=?, cookie_checked_at=?, email=COALESCE(NULLIF(email, ''), ?)
               WHERE id=?""",
            (str(target), f"GitHub OAuth valid ({login})", now_ts, login, account_id),
        )
    log_event(
        "INFO",
        "github",
        f"GitHub authorized for account {acc['name']} (login={login})",
        event_code="gh_authorized",
        event_params={"account": acc["name"], "login": login},
    )
    return {
        "ok": True,
        "status": "authorized",
        "auth_mode": "oauth",
        "login": login,
        "token_masked": _mask_token(token),
        "message_code": "gh_auth_saved",
        "message_params": {"login": login},
        "message": f"GitHub authorized ({login})",
    }


@router.get("/accounts/{account_id}/starred")
async def list_github_starred(account_id: int, max_pages: int = 2):
    acc = _get_github_account(account_id)
    chk = await check_github_account(acc.get("cookie_path"))
    if not chk.get("valid"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": chk.get("message_code", "gh_token_missing"),
                "message": chk.get("message", "GitHub token not configured"),
                "params": chk.get("message_params", {}),
            },
        )
    creds = load_github_credentials(acc.get("cookie_path"))
    all_repos = await fetch_starred_repos(creds["token"], max_pages=max(1, min(max_pages, 5)))
    public_repos = [r for r in all_repos if not r.get("private")]
    excluded_private = len(all_repos) - len(public_repos)

    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cid, extra_meta FROM conversations WHERE account_id = ? AND platform = 'github'",
            (account_id,),
        ).fetchall()
    idx_map = {}
    import json

    for row in rows:
        try:
            meta = json.loads(row["extra_meta"] or "{}")
        except Exception:
            meta = {}
        idx_map[row["cid"]] = meta.get("deepwiki_indexed")

    items = []
    for r in public_repos:
        full_name = r.get("full_name", "")
        cid = f"gh_{full_name.strip().lower()}"
        items.append(
            {
                "full_name": full_name,
                "description": r.get("description") or "",
                "html_url": r.get("html_url") or "",
                "deepwiki_url": f"{DEEPWIKI_WEB_BASE}/{full_name}",
                "deepwiki_indexed": idx_map.get(cid),
                "language": r.get("language") or "",
                "stars": r.get("stargazers_count") or 0,
                "pushed_at": (r.get("pushed_at") or r.get("updated_at") or "")[:10],
            }
        )
    return {"items": items, "count": len(items), "excluded_private": excluded_private}
