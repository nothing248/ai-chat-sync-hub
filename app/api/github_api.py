"""GitHub Stars & DeepWiki MCP API endpoints."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import get_conn
from app.logging_util import log_event
from app.platforms.github_stars import (
    _mask_token,
    _utc_now,
    check_github_account,
    fetch_starred_repos,
    load_github_credentials,
    save_github_credentials,
    verify_github_token,
)

router = APIRouter(prefix="/api/github", tags=["github"])


class GitHubAuthRequest(BaseModel):
    token: str


def _get_github_account(account_id: int) -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": "account_not_found", "message": "Account not found"})
    d = dict(row)
    if (d.get("platform") or "") != "github":
        raise HTTPException(status_code=400, detail={"code": "not_github_account", "message": "Account is not a GitHub source"})
    return d


@router.get("/accounts/{account_id}/auth")
def get_github_auth(account_id: int):
    acc = _get_github_account(account_id)
    creds = load_github_credentials(acc.get("cookie_path"))
    token = creds.get("token", "")
    return {
        "configured": bool(token),
        "login": creds.get("login", ""),
        "name": creds.get("name", ""),
        "token_masked": _mask_token(token),
        "updated_at": creds.get("updated_at", ""),
        "status": acc.get("cookie_status", "missing"),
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
    target = save_github_credentials(account_id, acc["name"], token, user)
    now_ts = _utc_now()
    with get_conn() as conn:
        conn.execute(
            """UPDATE accounts
               SET cookie_path=?, cookie_count=1, cookie_status='valid',
                   cookie_message=?, cookie_checked_at=?, email=COALESCE(NULLIF(email, ''), ?)
               WHERE id=?""",
            (str(target), f"GitHub token valid ({login})", now_ts, login, account_id),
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
    repos = await fetch_starred_repos(creds["token"], max_pages=max(1, min(max_pages, 5)))
    items = [
        {
            "full_name": r.get("full_name", ""),
            "description": r.get("description") or "",
            "html_url": r.get("html_url") or "",
            "language": r.get("language") or "",
            "stars": r.get("stargazers_count") or 0,
            "pushed_at": (r.get("pushed_at") or r.get("updated_at") or "")[:10],
        }
        for r in repos
    ]
    return {"items": items, "count": len(items)}
