"""Aggregated Web Fetch source with multi-account ordered fallback and quality gate.

Data model (stored in SQLite settings table, preserving existing conversations):
- web_fetch_accounts      : JSON list of provider account instances in priority order
                            (index 0 = highest priority). Supports multiple instances
                            of the same provider type.
- web_fetch_sync_settings : JSON object {min_chars, timeout_seconds}.
- web_fetch_migrated_v2   : "1" once one-time migration/seeding has completed (idempotent).

Legacy key `web_fetch_config` is kept read-only after migration for safety/rollback.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, get_conn, set_settings
from app.logging_util import log_event

PROVIDER_TYPES: list[str] = [
    "jina",
    "firecrawl",
    "ai_openai",
    "ai_anthropic",
    "ai_gemini",
    "crawl4ai",
    "scrapling",
]

# Backward-compatible alias
ALL_PROVIDERS = PROVIDER_TYPES

PROVIDER_META: dict[str, dict[str, Any]] = {
    "jina": {
        "type": "jina",
        "fields": ["api_key"],
        "required": [],
        "defaults": {},
    },
    "firecrawl": {
        "type": "firecrawl",
        "fields": ["endpoint", "api_key"],
        "required": ["endpoint", "api_key"],
        "defaults": {"endpoint": "https://api.firecrawl.dev/v1/scrape"},
    },
    "ai_openai": {
        "type": "ai_openai",
        "fields": ["base_url", "model", "api_key"],
        "required": ["base_url", "model", "api_key"],
        "defaults": {
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4o-mini",
        },
    },
    "ai_anthropic": {
        "type": "ai_anthropic",
        "fields": ["base_url", "model", "api_key"],
        "required": ["base_url", "model", "api_key"],
        "defaults": {
            "base_url": "https://api.anthropic.com",
            "model": "claude-3-5-haiku-latest",
        },
    },
    "ai_gemini": {
        "type": "ai_gemini",
        "fields": ["base_url", "model", "api_key"],
        "required": ["base_url", "model", "api_key"],
        "defaults": {
            "base_url": "https://generativelanguage.googleapis.com",
            "model": "gemini-2.0-flash",
        },
    },
    "crawl4ai": {
        "type": "crawl4ai",
        "fields": ["endpoint"],
        "required": ["endpoint"],
        "defaults": {"endpoint": "http://127.0.0.1:11235/crawl"},
    },
    "scrapling": {
        "type": "scrapling",
        "fields": [],
        "required": [],
        "defaults": {},
    },
}

DEFAULT_SYNC_SETTINGS: dict[str, int] = {
    "min_chars": 120,
    "timeout_seconds": 25,
}

_LEGACY_CONFIG_KEY = "web_fetch_config"
_ACCOUNTS_KEY = "web_fetch_accounts"
_SYNC_SETTINGS_KEY = "web_fetch_sync_settings"
_MIGRATED_KEY = "web_fetch_migrated_v2"

_DEFAULT_SEED_NAMES: dict[str, str] = {
    "jina": "Jina Default",
    "firecrawl": "Firecrawl Default",
    "crawl4ai": "Crawl4AI Local",
    "scrapling": "Scrapling Local",
    "ai_openai": "OpenAI Cleaner",
    "ai_anthropic": "Anthropic Cleaner",
    "ai_gemini": "Gemini Cleaner",
}

_BLOCK_PATTERNS = [
    re.compile(r"just a moment\.\.\.", re.I),
    re.compile(r"verify you are human", re.I),
    re.compile(r"enable javascript and cookies to continue", re.I),
    re.compile(r"attention required!\s*\|\s*cloudflare", re.I),
    re.compile(r"access denied\s*-\s*cloudflare", re.I),
    re.compile(r"cf-chl-bypass", re.I),
    re.compile(r"403 forbidden", re.I),
    re.compile(r"404 not found", re.I),
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}****{s[-4:]}"


def _safe_slug(text: str, fallback: str = "page") -> str:
    s = re.sub(r"[^\w\-]+", "-", (text or "").strip(), flags=re.UNICODE)
    s = re.sub(r"-+", "-", s).strip("-_ ")
    return s[:60] if s else fallback


def _url_cid(url: str) -> str:
    return "wf_" + hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:16]


def _short_hash(url: str) -> str:
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:8]


def _is_valid_http_url(url: str) -> bool:
    try:
        p = urlparse((url or "").strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def _new_account_id() -> str:
    return f"wf_acc_{uuid.uuid4().hex[:10]}"


def _clamp_sync_settings(raw: dict[str, Any] | None) -> dict[str, int]:
    d = raw or {}
    try:
        min_chars = int(d.get("min_chars") if d.get("min_chars") is not None else DEFAULT_SYNC_SETTINGS["min_chars"])
    except (TypeError, ValueError):
        min_chars = DEFAULT_SYNC_SETTINGS["min_chars"]
    try:
        timeout = int(d.get("timeout_seconds") if d.get("timeout_seconds") is not None else DEFAULT_SYNC_SETTINGS["timeout_seconds"])
    except (TypeError, ValueError):
        timeout = DEFAULT_SYNC_SETTINGS["timeout_seconds"]
    return {
        "min_chars": max(20, min(min_chars, 5000)),
        "timeout_seconds": max(5, min(timeout, 120)),
    }


def _build_legacy_account(ptype: str, legacy: dict[str, Any], now_ts: str) -> dict[str, Any]:
    meta = PROVIDER_META[ptype]
    acc: dict[str, Any] = {
        "id": _new_account_id(),
        "name": _DEFAULT_SEED_NAMES.get(ptype, ptype),
        "type": ptype,
        "enabled": False,
        "api_key": "",
        "endpoint": "",
        "base_url": "",
        "model": "",
        "created_at": now_ts,
        "updated_at": now_ts,
    }
    if ptype == "jina":
        acc["api_key"] = str(legacy.get("jina_api_key") or "").strip()
        acc["enabled"] = True
    elif ptype == "scrapling":
        acc["enabled"] = True
    elif ptype == "firecrawl":
        acc["endpoint"] = str(legacy.get("firecrawl_endpoint") or meta["defaults"]["endpoint"]).strip()
        acc["api_key"] = str(legacy.get("firecrawl_api_key") or "").strip()
        acc["enabled"] = bool(acc["api_key"])
    elif ptype == "crawl4ai":
        raw_ep = str(legacy.get("crawl4ai_endpoint") or "").strip()
        acc["endpoint"] = raw_ep or meta["defaults"]["endpoint"]
        acc["enabled"] = bool(raw_ep and raw_ep != meta["defaults"]["endpoint"])
    elif ptype == "ai_openai":
        acc["base_url"] = str(legacy.get("ai_openai_base_url") or meta["defaults"]["base_url"]).strip()
        acc["model"] = str(legacy.get("ai_openai_model") or meta["defaults"]["model"]).strip()
        acc["api_key"] = str(legacy.get("ai_openai_api_key") or "").strip()
        acc["enabled"] = bool(acc["api_key"])
    elif ptype == "ai_anthropic":
        acc["base_url"] = str(legacy.get("ai_anthropic_base_url") or meta["defaults"]["base_url"]).strip()
        acc["model"] = str(legacy.get("ai_anthropic_model") or meta["defaults"]["model"]).strip()
        acc["api_key"] = str(legacy.get("ai_anthropic_api_key") or "").strip()
        acc["enabled"] = bool(acc["api_key"])
    elif ptype == "ai_gemini":
        acc["base_url"] = str(legacy.get("ai_gemini_base_url") or meta["defaults"]["base_url"]).strip()
        acc["model"] = str(legacy.get("ai_gemini_model") or meta["defaults"]["model"]).strip()
        acc["api_key"] = str(legacy.get("ai_gemini_api_key") or "").strip()
        acc["enabled"] = bool(acc["api_key"])
    return acc


def ensure_migrated() -> None:
    """Idempotently migrate legacy flat `web_fetch_config` into ordered account instances."""
    settings = get_all_settings()
    if settings.get(_MIGRATED_KEY) == "1":
        return

    now_ts = _utc_now()
    raw_legacy = settings.get(_LEGACY_CONFIG_KEY, "")
    accounts: list[dict[str, Any]] = []
    sync_cfg = dict(DEFAULT_SYNC_SETTINGS)
    mode = "seed"

    if raw_legacy:
        try:
            legacy = json.loads(raw_legacy)
        except Exception:
            legacy = {}
        if isinstance(legacy, dict) and legacy:
            mode = "legacy"
            sync_cfg = _clamp_sync_settings(legacy)
            raw_prio = legacy.get("priority") if isinstance(legacy.get("priority"), list) else []
            ordered = [str(p).strip() for p in raw_prio if str(p).strip() in PROVIDER_TYPES]
            for p in PROVIDER_TYPES:
                if p not in ordered:
                    ordered.append(p)
            for ptype in ordered:
                accounts.append(_build_legacy_account(ptype, legacy, now_ts))

    if not accounts:
        # Fresh install without legacy config: seed the two zero-key fallback accounts
        # matching previous default effective behavior (Jina -> Scrapling).
        accounts = [
            {
                "id": _new_account_id(),
                "name": _DEFAULT_SEED_NAMES["jina"],
                "type": "jina",
                "enabled": True,
                "api_key": "",
                "endpoint": "",
                "base_url": "",
                "model": "",
                "created_at": now_ts,
                "updated_at": now_ts,
            },
            {
                "id": _new_account_id(),
                "name": _DEFAULT_SEED_NAMES["scrapling"],
                "type": "scrapling",
                "enabled": True,
                "api_key": "",
                "endpoint": "",
                "base_url": "",
                "model": "",
                "created_at": now_ts,
                "updated_at": now_ts,
            },
        ]

    set_settings(
        {
            _ACCOUNTS_KEY: json.dumps(accounts, ensure_ascii=False),
            _SYNC_SETTINGS_KEY: json.dumps(sync_cfg, ensure_ascii=False),
            _MIGRATED_KEY: "1",
        }
    )
    log_event(
        "INFO",
        "web_fetch",
        f"Web Fetch migrated ({mode}): accounts={len(accounts)}, min_chars={sync_cfg['min_chars']}, timeout={sync_cfg['timeout_seconds']}",
        event_code="wf_migrated",
        event_params={
            "mode": mode,
            "count": len(accounts),
            "min_chars": sync_cfg["min_chars"],
            "timeout": sync_cfg["timeout_seconds"],
        },
    )


def _read_accounts_raw() -> list[dict[str, Any]]:
    ensure_migrated()
    raw = get_all_settings().get(_ACCOUNTS_KEY, "")
    if not raw:
        return []
    try:
        items = json.loads(raw)
        return [x for x in items if isinstance(x, dict) and x.get("type") in PROVIDER_TYPES]
    except Exception:
        return []


def _write_accounts_raw(accounts: list[dict[str, Any]]) -> None:
    set_settings({_ACCOUNTS_KEY: json.dumps(accounts, ensure_ascii=False)})


def public_account(acc: dict[str, Any], order: int) -> dict[str, Any]:
    """Return non-sensitive view of a Web Fetch account (never exposes full API key)."""
    ptype = str(acc.get("type") or "")
    fields = PROVIDER_META.get(ptype, {}).get("fields", [])
    raw_key = str(acc.get("api_key") or "")
    out: dict[str, Any] = {
        "id": str(acc.get("id") or ""),
        "order": order,
        "name": str(acc.get("name") or ""),
        "type": ptype,
        "enabled": bool(acc.get("enabled", True)),
        "endpoint": str(acc.get("endpoint") or "") if "endpoint" in fields else "",
        "base_url": str(acc.get("base_url") or "") if "base_url" in fields else "",
        "model": str(acc.get("model") or "") if "model" in fields else "",
        "has_api_key": ("api_key" in fields) and bool(raw_key),
        "api_key_configured": ("api_key" in fields) and bool(raw_key),
        "api_key_masked": _mask_secret(raw_key) if "api_key" in fields else "",
        "created_at": str(acc.get("created_at") or ""),
        "updated_at": str(acc.get("updated_at") or ""),
    }
    return out


def list_accounts(masked: bool = True) -> list[dict[str, Any]]:
    items = _read_accounts_raw()
    if masked:
        return [public_account(acc, idx + 1) for idx, acc in enumerate(items)]
    return items


def _sanitize_account_fields(
    ptype: str,
    payload: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if ptype not in PROVIDER_TYPES:
        raise ValueError("wf_invalid_type")
    meta = PROVIDER_META[ptype]
    allowed = set(meta["fields"])
    required = set(meta["required"])
    defaults = meta["defaults"]

    name = str(payload.get("name") if "name" in payload else (existing.get("name") if existing else "")).strip()
    if not name:
        raise ValueError("wf_name_required")
    if len(name) > 80:
        name = name[:80]

    enabled = bool(payload["enabled"]) if "enabled" in payload else (bool(existing.get("enabled", True)) if existing else True)

    clean: dict[str, Any] = {
        "name": name,
        "type": ptype,
        "enabled": enabled,
        "api_key": "",
        "endpoint": "",
        "base_url": "",
        "model": "",
    }

    if "endpoint" in allowed:
        val = str(payload.get("endpoint") if "endpoint" in payload else (existing.get("endpoint") if existing else defaults.get("endpoint", ""))).strip()
        if "endpoint" in required and not val:
            raise ValueError("wf_endpoint_required")
        if val and not _is_valid_http_url(val):
            raise ValueError("wf_invalid_url")
        clean["endpoint"] = val

    if "base_url" in allowed:
        val = str(payload.get("base_url") if "base_url" in payload else (existing.get("base_url") if existing else defaults.get("base_url", ""))).strip()
        if "base_url" in required and not val:
            raise ValueError("wf_base_url_required")
        if val and not _is_valid_http_url(val):
            raise ValueError("wf_invalid_url")
        clean["base_url"] = val.rstrip("/")

    if "model" in allowed:
        val = str(payload.get("model") if "model" in payload else (existing.get("model") if existing else defaults.get("model", ""))).strip()
        if "model" in required and not val:
            raise ValueError("wf_model_required")
        clean["model"] = val

    if "api_key" in allowed:
        incoming = str(payload.get("api_key") or "").strip() if "api_key" in payload else ""
        if existing is not None:
            # Blank or masked string preserves existing secret
            if not incoming or "****" in incoming:
                clean["api_key"] = str(existing.get("api_key") or "")
            else:
                clean["api_key"] = incoming
        else:
            clean["api_key"] = incoming
        if "api_key" in required and not clean["api_key"]:
            raise ValueError("wf_api_key_required")

    return clean


def create_account(payload: dict[str, Any]) -> dict[str, Any]:
    accounts = _read_accounts_raw()
    ptype = str(payload.get("type") or "").strip()
    clean = _sanitize_account_fields(ptype, payload, existing=None)
    now_ts = _utc_now()
    rec = {
        "id": _new_account_id(),
        **clean,
        "created_at": now_ts,
        "updated_at": now_ts,
    }
    accounts.append(rec)
    _write_accounts_raw(accounts)
    log_event(
        "INFO",
        "web_fetch",
        f"Web Fetch account created: name={rec['name']}, type={ptype}, enabled={rec['enabled']}",
        event_code="wf_account_created",
        event_params={"name": rec["name"], "type": ptype, "enabled": rec["enabled"]},
    )
    return public_account(rec, len(accounts))


def update_account(account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    accounts = _read_accounts_raw()
    for idx, acc in enumerate(accounts):
        if str(acc.get("id")) != str(account_id):
            continue
        # Type is locked after creation
        if payload.get("type") and str(payload["type"]).strip() != str(acc.get("type")):
            raise ValueError("wf_type_locked")
        clean = _sanitize_account_fields(str(acc["type"]), payload, existing=acc)
        now_ts = _utc_now()
        updated = {
            **acc,
            **clean,
            "updated_at": now_ts,
        }
        accounts[idx] = updated
        _write_accounts_raw(accounts)
        log_event(
            "INFO",
            "web_fetch",
            f"Web Fetch account updated: name={updated['name']}, type={updated['type']}, enabled={updated['enabled']}",
            event_code="wf_account_updated",
            event_params={"name": updated["name"], "type": updated["type"], "enabled": updated["enabled"]},
        )
        return public_account(updated, idx + 1)
    raise LookupError("wf_account_not_found")


def toggle_account(account_id: str, enabled: bool) -> dict[str, Any]:
    accounts = _read_accounts_raw()
    for idx, acc in enumerate(accounts):
        if str(acc.get("id")) != str(account_id):
            continue
        acc["enabled"] = bool(enabled)
        acc["updated_at"] = _utc_now()
        _write_accounts_raw(accounts)
        log_event(
            "INFO",
            "web_fetch",
            f"Web Fetch account toggled: name={acc['name']}, enabled={acc['enabled']}",
            event_code="wf_account_toggled",
            event_params={"name": acc["name"], "enabled": acc["enabled"]},
        )
        return public_account(acc, idx + 1)
    raise LookupError("wf_account_not_found")


def delete_account(account_id: str) -> dict[str, Any]:
    accounts = _read_accounts_raw()
    for idx, acc in enumerate(accounts):
        if str(acc.get("id")) != str(account_id):
            continue
        removed = accounts.pop(idx)
        _write_accounts_raw(accounts)
        log_event(
            "INFO",
            "web_fetch",
            f"Web Fetch account deleted: name={removed['name']}, type={removed['type']}",
            event_code="wf_account_deleted",
            event_params={"name": removed["name"], "type": removed["type"]},
        )
        return {"id": removed["id"], "name": removed["name"], "type": removed["type"]}
    raise LookupError("wf_account_not_found")


def reorder_accounts(ordered_ids: list[str]) -> list[dict[str, Any]]:
    accounts = _read_accounts_raw()
    by_id = {str(a["id"]): a for a in accounts}
    clean_ids = [str(i).strip() for i in (ordered_ids or []) if str(i).strip()]
    if len(clean_ids) != len(accounts) or set(clean_ids) != set(by_id.keys()):
        raise ValueError("wf_reorder_invalid")
    now_ts = _utc_now()
    reordered = []
    for aid in clean_ids:
        item = dict(by_id[aid])
        item["updated_at"] = now_ts
        reordered.append(item)
    _write_accounts_raw(reordered)
    log_event(
        "INFO",
        "web_fetch",
        f"Web Fetch accounts reordered: count={len(reordered)}",
        event_code="wf_accounts_reordered",
        event_params={"count": len(reordered)},
    )
    return [public_account(acc, idx + 1) for idx, acc in enumerate(reordered)]


def load_sync_settings() -> dict[str, int]:
    ensure_migrated()
    raw = get_all_settings().get(_SYNC_SETTINGS_KEY, "")
    if not raw:
        return dict(DEFAULT_SYNC_SETTINGS)
    try:
        return _clamp_sync_settings(json.loads(raw))
    except Exception:
        return dict(DEFAULT_SYNC_SETTINGS)


def save_sync_settings(updates: dict[str, Any]) -> dict[str, int]:
    cur = load_sync_settings()
    merged = {**cur, **{k: v for k, v in updates.items() if k in ("min_chars", "timeout_seconds") and v is not None}}
    clean = _clamp_sync_settings(merged)
    set_settings({_SYNC_SETTINGS_KEY: json.dumps(clean, ensure_ascii=False)})
    log_event(
        "INFO",
        "web_fetch",
        f"Web Fetch sync settings updated: min_chars={clean['min_chars']}, timeout={clean['timeout_seconds']}",
        event_code="wf_config_updated",
        event_params={"min_chars": clean["min_chars"], "timeout": clean["timeout_seconds"]},
    )
    return clean


def ensure_default_webfetch_account() -> dict[str, Any]:
    """Ensure the internal host row in `accounts` exists so conversations FK stays valid."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE platform = 'web_fetch' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if row:
            return dict(row)
        now_ts = _utc_now()
        name = "web-fetch"
        if conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone():
            name = "web-fetch-default"
        cur = conn.execute(
            """INSERT INTO accounts
               (platform, name, email, enabled, source_mode, cookie_count, cookie_status,
                cookie_message, created_at, updated_at)
               VALUES ('web_fetch', ?, 'web-fetch', 1, 'local', 0, 'valid',
                       'Aggregated Web Fetch ready', ?, ?)""",
            (name, now_ts, now_ts),
        )
        created = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(cur.lastrowid),)).fetchone()
        return dict(created)


class _SimpleHTMLToMarkdown(HTMLParser):
    """Lightweight HTML-to-Markdown cleaner stripping scripts, styles, nav, and footers."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "aside", "iframe"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.out: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3", "h4"):
            self.out.append("\n\n" + "#" * int(t[1]) + " ")
        elif t in ("p", "div", "section", "article", "br", "tr"):
            self.out.append("\n")
        elif t == "li":
            self.out.append("\n- ")
        elif t == "pre":
            self.out.append("\n```\n")
        elif t == "code":
            self.out.append("`")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = False
        elif t in ("h1", "h2", "h3", "h4", "p"):
            self.out.append("\n")
        elif t == "pre":
            self.out.append("\n```\n")
        elif t == "code":
            self.out.append("`")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        txt = html.unescape(data or "")
        if self._in_title:
            self.title_parts.append(txt)
        else:
            self.out.append(txt)

    def get_result(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", "".join(self.title_parts)).strip()
        raw = "".join(self.out)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        cleaned: list[str] = []
        blank_run = 0
        for ln in lines:
            if not ln:
                blank_run += 1
                if blank_run <= 1:
                    cleaned.append("")
            else:
                blank_run = 0
                cleaned.append(ln)
        return title, "\n".join(cleaned).strip()


def clean_html_to_markdown(raw_html: str) -> tuple[str, str]:
    parser = _SimpleHTMLToMarkdown()
    parser.feed(raw_html or "")
    parser.close()
    return parser.get_result()


def evaluate_quality_gate(markdown: str, *, min_chars: int = 120) -> tuple[bool, str]:
    """Quality gate: enforce minimum length, block anti-bot/error pages, check non-empty ratio."""
    text = (markdown or "").strip()
    if len(text) < min_chars:
        return False, f"too_short({len(text)}<{min_chars})"
    sample = text[:1500]
    for pat in _BLOCK_PATTERNS:
        if pat.search(sample) and len(text) < 2000:
            return False, f"blocked_or_error_page({pat.pattern[:24]})"
    non_ws = len(re.sub(r"\s+", "", text))
    if non_ws < int(min_chars * 0.7):
        return False, f"low_density({non_ws})"
    return True, "ok"


def _extract_title_from_md(md: str, url: str) -> str:
    m = re.search(r"^#\s+(.+?)\s*$", md or "", re.M)
    if m:
        return m.group(1).strip()[:120]
    m2 = re.search(r"^Title:\s*(.+?)\s*$", md or "", re.M)
    if m2:
        return m2.group(1).strip()[:120]
    p = urlparse(url)
    path_tail = (p.path or "").strip("/").split("/")[-1]
    return f"{p.netloc} {path_tail}".strip()[:120] or url[:120]


async def _fetch_jina(url: str, acc: dict[str, Any], timeout: int) -> tuple[str, str]:
    headers = {"Accept": "text/markdown", "User-Agent": "ai-sync-hub/0.4.0"}
    api_key = str(acc.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as hc:
        r = await hc.get(f"https://r.jina.ai/{url}", headers=headers)
    if r.status_code != 200:
        raise RuntimeError(f"Jina HTTP {r.status_code}")
    md = r.text.strip()
    return _extract_title_from_md(md, url), md


async def _fetch_firecrawl(url: str, acc: dict[str, Any], timeout: int) -> tuple[str, str]:
    key = str(acc.get("api_key") or "").strip()
    if not key:
        raise RuntimeError("firecrawl_api_key_missing")
    ep = str(acc.get("endpoint") or PROVIDER_META["firecrawl"]["defaults"]["endpoint"]).strip()
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=timeout) as hc:
        r = await hc.post(ep, headers=headers, json={"url": url, "formats": ["markdown"]})
    if r.status_code != 200:
        raise RuntimeError(f"Firecrawl HTTP {r.status_code}")
    data = r.json()
    inner = data.get("data") if isinstance(data, dict) else {}
    md = str((inner or {}).get("markdown") or "").strip()
    title = str((inner or {}).get("metadata", {}).get("title") or _extract_title_from_md(md, url))
    return title, md


async def _fetch_crawl4ai(url: str, acc: dict[str, Any], timeout: int) -> tuple[str, str]:
    ep = str(acc.get("endpoint") or PROVIDER_META["crawl4ai"]["defaults"]["endpoint"]).strip()
    if not ep:
        raise RuntimeError("crawl4ai_endpoint_missing")
    async with httpx.AsyncClient(timeout=timeout) as hc:
        r = await hc.post(ep, json={"urls": [url], "priority": 1})
    if r.status_code != 200:
        raise RuntimeError(f"Crawl4AI HTTP {r.status_code}")
    data = r.json()
    results = data.get("results") or []
    if not results:
        raise RuntimeError("crawl4ai_empty_results")
    first = results[0]
    md = str(first.get("markdown") or first.get("cleaned_html") or "").strip()
    if isinstance(first.get("markdown"), dict):
        md = str(first["markdown"].get("raw_markdown") or "").strip()
    return _extract_title_from_md(md, url), md


async def _fetch_scrapling_raw_html(url: str, timeout: int) -> str:
    try:
        from scrapling.fetchers import Fetcher  # type: ignore

        page = await asyncio.to_thread(Fetcher.get, url)
        return str(getattr(page, "html_content", "") or getattr(page, "body", "") or "")
    except Exception:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
        }
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as hc:
            r = await hc.get(url, headers=headers)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.text


async def _fetch_scrapling(url: str, acc: dict[str, Any], timeout: int) -> tuple[str, str]:
    raw_html = await _fetch_scrapling_raw_html(url, timeout)
    title, md = clean_html_to_markdown(raw_html)
    return title or _extract_title_from_md(md, url), md


def _clean_prompt(url: str, raw_text: str) -> str:
    return (
        "Convert the following web page content into clean, structured Markdown. "
        "Remove navigation menus, ads, cookie banners, and duplicate footer text. "
        "Preserve headings, lists, tables, and code blocks verbatim. Output Markdown only.\n\n"
        f"URL: {url}\n\nCONTENT:\n{raw_text[:18000]}"
    )


async def _fetch_ai_openai(url: str, acc: dict[str, Any], timeout: int) -> tuple[str, str]:
    key = str(acc.get("api_key") or "").strip()
    if not key:
        raise RuntimeError("ai_openai_api_key_missing")
    base = str(acc.get("base_url") or PROVIDER_META["ai_openai"]["defaults"]["base_url"]).rstrip("/")
    model = str(acc.get("model") or PROVIDER_META["ai_openai"]["defaults"]["model"]).strip()
    _, cleaned = await _fetch_scrapling(url, acc, timeout)
    async with httpx.AsyncClient(timeout=timeout + 15) as hc:
        r = await hc.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"model": model, "messages": [{"role": "user", "content": _clean_prompt(url, cleaned)}], "temperature": 0.1},
        )
    if r.status_code != 200:
        raise RuntimeError(f"OpenAI HTTP {r.status_code}")
    md = str(r.json()["choices"][0]["message"]["content"] or "").strip()
    return _extract_title_from_md(md, url), md


async def _fetch_ai_anthropic(url: str, acc: dict[str, Any], timeout: int) -> tuple[str, str]:
    key = str(acc.get("api_key") or "").strip()
    if not key:
        raise RuntimeError("ai_anthropic_api_key_missing")
    base = str(acc.get("base_url") or PROVIDER_META["ai_anthropic"]["defaults"]["base_url"]).rstrip("/")
    model = str(acc.get("model") or PROVIDER_META["ai_anthropic"]["defaults"]["model"]).strip()
    _, cleaned = await _fetch_scrapling(url, acc, timeout)
    async with httpx.AsyncClient(timeout=timeout + 15) as hc:
        r = await hc.post(
            f"{base}/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={"model": model, "max_tokens": 4096, "messages": [{"role": "user", "content": _clean_prompt(url, cleaned)}]},
        )
    if r.status_code != 200:
        raise RuntimeError(f"Anthropic HTTP {r.status_code}")
    blocks = r.json().get("content") or []
    md = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
    return _extract_title_from_md(md, url), md


async def _fetch_ai_gemini(url: str, acc: dict[str, Any], timeout: int) -> tuple[str, str]:
    key = str(acc.get("api_key") or "").strip()
    if not key:
        raise RuntimeError("ai_gemini_api_key_missing")
    base = str(acc.get("base_url") or PROVIDER_META["ai_gemini"]["defaults"]["base_url"]).rstrip("/")
    model = str(acc.get("model") or PROVIDER_META["ai_gemini"]["defaults"]["model"]).strip()
    _, cleaned = await _fetch_scrapling(url, acc, timeout)
    async with httpx.AsyncClient(timeout=timeout + 15) as hc:
        r = await hc.post(
            f"{base}/v1beta/models/{model}:generateContent",
            params={"key": key},
            headers={"Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": _clean_prompt(url, cleaned)}]}]},
        )
    if r.status_code != 200:
        raise RuntimeError(f"Gemini HTTP {r.status_code}")
    parts = r.json()["candidates"][0]["content"]["parts"]
    md = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    return _extract_title_from_md(md, url), md


_PROVIDER_FN = {
    "jina": _fetch_jina,
    "firecrawl": _fetch_firecrawl,
    "crawl4ai": _fetch_crawl4ai,
    "scrapling": _fetch_scrapling,
    "ai_openai": _fetch_ai_openai,
    "ai_anthropic": _fetch_ai_anthropic,
    "ai_gemini": _fetch_ai_gemini,
}


async def fetch_url_with_fallback(
    url: str,
    *,
    accounts: list[dict[str, Any]] | None = None,
    sync_settings: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Fetch a single URL strictly following enabled account list order and quality gate."""
    if not _is_valid_http_url(url):
        return {"ok": False, "url": url, "error": "invalid_url", "attempts": []}

    enabled_accounts = [
        a for a in (accounts if accounts is not None else _read_accounts_raw()) if bool(a.get("enabled", True))
    ]
    if not enabled_accounts:
        return {"ok": False, "url": url, "error": "wf_no_enabled_accounts", "attempts": []}

    cfg = sync_settings or load_sync_settings()
    min_chars = int(cfg["min_chars"])
    timeout = int(cfg["timeout_seconds"])

    attempts: list[dict[str, Any]] = []
    for acc in enabled_accounts:
        ptype = str(acc.get("type") or "")
        acc_id = str(acc.get("id") or "")
        acc_name = str(acc.get("name") or ptype)
        fn = _PROVIDER_FN.get(ptype)
        if not fn:
            continue
        try:
            title, md = await fn(url, acc, timeout)
            ok, reason = evaluate_quality_gate(md, min_chars=min_chars)
            if ok:
                attempts.append(
                    {
                        "account_id": acc_id,
                        "account_name": acc_name,
                        "provider": ptype,
                        "status": "ok",
                        "chars": len(md),
                        "reason": "ok",
                    }
                )
                return {
                    "ok": True,
                    "url": url,
                    "account_id": acc_id,
                    "account_name": acc_name,
                    "provider": ptype,
                    "title": title,
                    "markdown": md,
                    "chars": len(md),
                    "attempts": attempts,
                }
            attempts.append(
                {
                    "account_id": acc_id,
                    "account_name": acc_name,
                    "provider": ptype,
                    "status": "gate_rejected",
                    "chars": len(md),
                    "reason": reason,
                }
            )
        except Exception as exc:
            attempts.append(
                {
                    "account_id": acc_id,
                    "account_name": acc_name,
                    "provider": ptype,
                    "status": "error",
                    "reason": str(exc)[:120],
                }
            )

    return {"ok": False, "url": url, "error": "all_providers_failed", "attempts": attempts}


def _persist_fetched_page(host_account_id: int, host_account_name: str, result: dict[str, Any]) -> str:
    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    out_dir = storage_root / "web_fetch" / _safe_slug(host_account_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    url = result["url"]
    title = result.get("title") or url
    provider = result.get("provider") or "unknown"
    acc_name = result.get("account_name") or provider
    body_md = result.get("markdown") or ""
    now_ts = _utc_now()
    conv_date = now_ts[:10]
    cid = _url_cid(url)

    doc = "\n".join(
        [
            "---",
            "platform: web_fetch",
            f"url: {url}",
            f"account_name: {acc_name}",
            f"provider: {provider}",
            f"title: {title}",
            f"chars: {len(body_md)}",
            f"fetched_at: {now_ts}",
            "---",
            "",
            f"# {title}",
            "",
            f"- **Source URL**: [{url}]({url})",
            f"- **Fetched Via**: `{acc_name}` ({provider})",
            f"- **Fetched At**: {now_ts}",
            "",
            body_md,
            "",
        ]
    )
    fname = f"{conv_date}_{_safe_slug(title)}_{_short_hash(url)}.md"
    fpath = out_dir / fname
    fpath.write_text(doc, encoding="utf-8")

    meta = {
        "url": url,
        "account_id": result.get("account_id") or "",
        "account_name": acc_name,
        "provider": provider,
        "chars": len(body_md),
        "attempts": result.get("attempts") or [],
        "has_model_reply": True,
    }
    remote_ts = datetime.now(timezone.utc).timestamp()

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM conversations WHERE account_id = ? AND platform = 'web_fetch' AND cid = ?",
            (host_account_id, cid),
        ).fetchone()
        if existing:
            conn.execute(
                """UPDATE conversations
                   SET title=?, conv_date=?, remote_timestamp=?, file_path=?, turn_count=1,
                       change_status='updated', extra_meta=?, last_synced_at=?, deleted_at=''
                   WHERE id=?""",
                (title, conv_date, remote_ts, str(fpath), json.dumps(meta, ensure_ascii=False), now_ts, existing["id"]),
            )
        else:
            conn.execute(
                """INSERT INTO conversations
                   (platform, account_id, cid, title, is_pinned, remote_timestamp, conv_date,
                    file_path, turn_count, change_status, extra_meta, first_synced_at, last_synced_at, deleted_at)
                   VALUES ('web_fetch', ?, ?, ?, 0, ?, ?, ?, 1, 'new', ?, ?, ?, '')""",
                (host_account_id, cid, title, remote_ts, conv_date, str(fpath), json.dumps(meta, ensure_ascii=False), now_ts, now_ts),
            )
    return str(fpath)


async def batch_fetch_urls(urls: list[str]) -> dict[str, Any]:
    all_accounts = _read_accounts_raw()
    enabled_accounts = [a for a in all_accounts if bool(a.get("enabled", True))]
    if not enabled_accounts:
        raise ValueError("wf_no_enabled_accounts")

    sync_cfg = load_sync_settings()
    clean_urls: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        u = (raw or "").strip()
        if not u or u in seen:
            continue
        seen.add(u)
        clean_urls.append(u)

    host_acc = ensure_default_webfetch_account()
    account_id = int(host_acc["id"])
    account_name = str(host_acc["name"])
    started_at = _utc_now()

    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at) VALUES ('web_fetch', ?, ?, 'manual', 'running', ?)",
            (account_id, account_name, started_at),
        )
        run_id = int(cur.lastrowid)

    items: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0
    for url in clean_urls:
        res = await fetch_url_with_fallback(url, accounts=enabled_accounts, sync_settings=sync_cfg)
        if res.get("ok"):
            fpath = _persist_fetched_page(account_id, account_name, res)
            succeeded += 1
            items.append(
                {
                    "url": url,
                    "ok": True,
                    "account_id": res["account_id"],
                    "account_name": res["account_name"],
                    "provider": res["provider"],
                    "title": res["title"],
                    "chars": res["chars"],
                    "file_path": fpath,
                    "attempts": res["attempts"],
                }
            )
        else:
            failed += 1
            items.append(
                {
                    "url": url,
                    "ok": False,
                    "error": res.get("error", "failed"),
                    "attempts": res.get("attempts", []),
                }
            )

    status = "success" if failed == 0 else ("partial" if succeeded > 0 else "failed")
    finished_at = _utc_now()
    with get_conn() as conn:
        conn.execute(
            """UPDATE sync_runs
               SET status=?, finished_at=?, total_found=?, added_count=?, updated_count=0,
                   unchanged_count=0, failed_count=?
               WHERE id=?""",
            (status, finished_at, len(clean_urls), succeeded, failed, run_id),
        )
        conn.execute(
            "UPDATE accounts SET last_sync_at=?, last_sync_status=?, updated_at=? WHERE id=?",
            (finished_at, status, finished_at, account_id),
        )

    log_event(
        "INFO" if failed == 0 else "WARNING",
        "web_fetch",
        f"Web Fetch batch finished: total={len(clean_urls)}, ok={succeeded}, failed={failed}",
        event_code="wf_batch_done",
        event_params={"total": len(clean_urls), "ok": succeeded, "failed": failed},
    )
    return {
        "ok": succeeded > 0 or len(clean_urls) == 0,
        "status": status,
        "total": len(clean_urls),
        "succeeded": succeeded,
        "failed": failed,
        "items": items,
        "message_code": "wf_batch_done",
        "message_params": {"total": len(clean_urls), "ok": succeeded, "failed": failed},
    }
