"""Agent CLI 会话自动发现、统一解析、脱敏与增量导入引擎"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_blocklisted_cids, get_conn, get_setting, now_str
from app.logging_util import log_event
from app.platforms import list_cli_platform_ids

_cli_sync_lock = threading.Lock()

MAX_TOOL_OUTPUT_CHARS = 4000
MAX_TOOL_ARG_CHARS = 48
MAX_TOOL_SUMMARY_ITEMS = 3

# 优先提取的关键参数键名（确定性顺序）
_PRIORITY_TOOL_ARG_KEYS: tuple[str, ...] = (
    "toolSummary",
    "path",
    "Path",
    "file_path",
    "filepath",
    "CommandLine",
    "command",
    "cmd",
    "query",
    "url",
    "pattern",
    "Target",
    "Action",
    "action",
    "description",
    "recipient",
    "Recipient",
    "name",
)

# 敏感信息脱敏正则（仅掩码常见凭证，避免泄露到看板 Markdown）
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED:PRIVATE_KEY]"),
    (re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{16,}\b"), "[REDACTED:API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED:GH_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:AWS_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{25,}\b"), "[REDACTED:GOOGLE_KEY]"),
    (re.compile(r"\b(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1[REDACTED:BEARER]"),
]

# 工具默认相对主目录的会话根目录配置
CLI_TOOL_SPECS: dict[str, dict[str, Any]] = {
    "antigravity": {
        "rel_paths": [
            ".gemini/antigravity-cli/brain",
            ".gemini/antigravity/brain",
        ],
        "summary_db_rel": ".gemini/antigravity-cli/conversation_summaries.db",
        "excludes": ["*oauth-token*", "credential-user-scope", "settings.json", "mcp_config.json", "*.log", "conversations/*.db"],
    },
    "pi": {
        "rel_paths": [".pi/agent/sessions"],
        "excludes": ["models-store.json", "SYSTEM.md"],
    },
    "claude_code": {
        "rel_paths": [".claude/projects"],
        "excludes": [".claude.json*", "settings.json*", "credentials*", "*.lock"],
    },
    "grok": {
        "rel_paths": [".grok/sessions"],
        "excludes": ["auth.json", "agent_id", "config.toml", "settings_cache.json", "tool_definitions.json", "*.lock"],
    },
    "deepseek_dsh": {
        "rel_paths": [".dsh/sessions"],
        "excludes": [".credentials.yaml", ".anonymous-user-id", "*.lock"],
    },
    "hermes": {
        "rel_paths": [".hermes/sessions", ".hermes"],
        "excludes": [".env", "*.env", "*token*", "*key*", "*.lock"],
    },
}


@dataclass
class ParsedTurn:
    role: str  # "user" | "model"
    text: str
    tools: list[str] = field(default_factory=list)
    timestamp: str = ""


@dataclass
class ParsedSession:
    platform: str
    cid: str
    title: str
    project: str = ""
    project_slug: str = "default"
    model: str = ""
    git_branch: str = ""
    created_at: str = ""
    updated_at: str = ""
    remote_timestamp: float = 0.0
    turns: list[ParsedTurn] = field(default_factory=list)
    is_subagent: bool = False
    source_path: str = ""
    extra_meta: dict[str, Any] = field(default_factory=dict)


def redact_secrets(text: str) -> str:
    if not text:
        return ""
    out = text
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def safe_slug(value: str, fallback: str = "default", max_len: int = 48) -> str:
    s = (value or "").strip()
    if not s:
        return fallback
    s = re.sub(r"[\\/:*?\"<>|\s]+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-._")
    if not s:
        return fallback
    return s[:max_len]


def normalize_project_slug(project: str) -> str:
    p = (project or "").strip()
    if not p:
        return "default"
    # 去掉常见用户主目录前缀
    p = re.sub(r"^/(?:home|Users)/[^/]+/?", "", p)
    p = p.strip("/")
    if not p:
        return "home"
    parts = [x for x in re.split(r"[/\\]+", p) if x]
    if len(parts) >= 2:
        return safe_slug("--".join(parts[-2:]), fallback="default", max_len=64)
    return safe_slug(parts[0], fallback="default", max_len=64)


def decode_encoded_cwd(dirname: str) -> str:
    name = (dirname or "").strip()
    if not name:
        return ""
    if "%" in name:
        try:
            return unquote(name)
        except Exception:
            return name
    # Pi / DSH 格式：--home-dev-workspace-foo--
    if name.startswith("--") and name.endswith("--") and len(name) > 4:
        inner = name[2:-2]
        return "/" + inner.replace("-", "/")
    # Claude Code 格式：-home-dev-workspace-foo
    if name.startswith("-") and len(name) > 1:
        return "/" + name[1:].replace("-", "/")
    return name


def _parse_ts(val: Any, fallback: float = 0.0) -> tuple[float, str]:
    if val is None or val == "":
        ts = fallback
    elif isinstance(val, (int, float)):
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
    else:
        s = str(val).strip()
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
        except Exception:
            ts = fallback
    if ts <= 0:
        return 0.0, ""
    dt_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return ts, dt_str


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."


def _format_tool_summary(name: Any, args: Any = None, max_arg_chars: int = MAX_TOOL_ARG_CHARS) -> str:
    """将单次工具调用格式化为确定性短摘要：工具名 + 关键参数截断"""
    tname = _collapse_ws(str(name or "tool")) or "tool"
    parsed_args = args
    if isinstance(parsed_args, str):
        stripped = parsed_args.strip()
        if stripped.startswith("{"):
            try:
                parsed_args = json.loads(stripped)
            except Exception:
                parsed_args = stripped
        else:
            parsed_args = stripped

    arg_part = ""
    if isinstance(parsed_args, dict):
        # 优先提取语义最强的关键参数
        for key in _PRIORITY_TOOL_ARG_KEYS:
            val = parsed_args.get(key)
            if val is not None and str(val).strip():
                arg_part = _truncate_text(redact_secrets(_collapse_ws(str(val))), max_arg_chars)
                break
        if not arg_part:
            for k, v in parsed_args.items():
                if v is not None and str(v).strip():
                    vs = _truncate_text(redact_secrets(_collapse_ws(str(v))), max_arg_chars)
                    arg_part = f"{k}={vs}"
                    break
    elif parsed_args is not None and str(parsed_args).strip():
        arg_part = _truncate_text(redact_secrets(_collapse_ws(str(parsed_args))), max_arg_chars)

    return f"`{tname}` {arg_part}".strip() if arg_part else f"`{tname}`"


def _format_tools_one_line(tools: list[str], max_items: int = MAX_TOOL_SUMMARY_ITEMS) -> str:
    """将一组工具调用压缩为确定性一行 Markdown 摘要（不用模型）"""
    cleaned = [redact_secrets(_collapse_ws(t)) for t in tools if t and t.strip()]
    if not cleaned:
        return ""
    total = len(cleaned)
    shown = cleaned[:max_items]
    extra = total - len(shown)
    body = " · ".join(shown)
    if total == 1:
        return f"> 工具: {body}"
    suffix = f" (+{extra})" if extra > 0 else ""
    return f"> 工具({total}): {body}{suffix}"


def _extract_content_text(content: Any) -> tuple[str, list[str]]:
    """将字符串或块列表提取为纯文本 + 工具调用确定性摘要列表"""
    if isinstance(content, str):
        return content.strip(), []
    if not isinstance(content, list):
        return "", []

    texts: list[str] = []
    tools: list[str] = []
    for item in content:
        if isinstance(item, str):
            if item.strip():
                texts.append(item.strip())
            continue
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "").lower()
        if itype in ("text", "output_text", "input_text"):
            t = item.get("text") or item.get("content") or ""
            if isinstance(t, str) and t.strip():
                texts.append(t.strip())
        elif itype in ("tool_use", "function_call", "tool_call", "toolcall"):
            name = item.get("name") or item.get("tool") or "tool"
            args = item.get("args")
            if args is None:
                args = item.get("input")
            if args is None:
                args = item.get("arguments")
            tools.append(_format_tool_summary(name, args))
        elif itype == "tool_result":
            # 跳过工具返回结果正文，避免污染对话主体和膨胀体积
            continue
    return "\n\n".join(texts).strip(), tools


def _first_user_title(turns: list[ParsedTurn], fallback_id: str) -> str:
    for t in turns:
        if t.role == "user" and t.text:
            first_line = t.text.splitlines()[0].strip()
            first_line = re.sub(r"\s+", " ", first_line)
            if first_line:
                return first_line[:80]
    return f"会话 {fallback_id[:8]}"


def _dir_size(files: list[Path]) -> int:
    total = 0
    for f in files:
        try:
            total += f.stat().st_size
        except OSError:
            pass
    return total


def _latest_mtime(files: list[Path]) -> str:
    latest = 0.0
    for f in files:
        try:
            mt = f.stat().st_mtime
            if mt > latest:
                latest = mt
        except OSError:
            pass
    if latest <= 0:
        return ""
    return datetime.fromtimestamp(latest, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _find_antigravity_files(base_home: Path) -> list[Path]:
    found: dict[str, Path] = {}
    for rel in CLI_TOOL_SPECS["antigravity"]["rel_paths"]:
        brain_dir = base_home / rel
        if not brain_dir.exists():
            continue
        for child in sorted(brain_dir.iterdir()):
            if not child.is_dir():
                continue
            full_log = child / ".system_generated" / "logs" / "transcript_full.jsonl"
            short_log = child / ".system_generated" / "logs" / "transcript.jsonl"
            chosen = full_log if full_log.exists() else (short_log if short_log.exists() else None)
            if chosen and child.name not in found:
                found[child.name] = chosen
    return list(found.values())


def _find_pi_files(base_home: Path) -> list[Path]:
    root = base_home / ".pi" / "agent" / "sessions"
    if not root.exists():
        return []
    return sorted(root.glob("*/*.jsonl"))


def _find_claude_files(base_home: Path) -> list[Path]:
    root = base_home / ".claude" / "projects"
    if not root.exists():
        return []
    files = []
    for p in sorted(root.glob("*/*.jsonl")):
        if p.is_file():
            files.append(p)
    return files


def _find_grok_dirs(base_home: Path) -> list[Path]:
    root = base_home / ".grok" / "sessions"
    if not root.exists():
        return []
    dirs = []
    for cwd_dir in sorted(root.iterdir()):
        if not cwd_dir.is_dir():
            continue
        for sdir in sorted(cwd_dir.iterdir()):
            if not sdir.is_dir():
                continue
            if (sdir / "chat_history.jsonl").exists() or (sdir / "summary.json").exists():
                dirs.append(sdir)
    return dirs


def _find_dsh_files(base_home: Path) -> list[Path]:
    root = base_home / ".dsh" / "sessions"
    if not root.exists():
        return []
    return sorted(root.glob("*/*/session.v4.jsonl.zstd"))


def _find_hermes_sources(base_home: Path) -> list[Path]:
    sources: list[Path] = []
    hermes_root = base_home / ".hermes"
    if not hermes_root.exists():
        return []
    db = hermes_root / "state.db"
    if db.exists():
        sources.append(db)
    for prof_db in sorted(hermes_root.glob("profiles/*/state.db")):
        sources.append(prof_db)
    sess_dir = hermes_root / "sessions"
    if sess_dir.exists():
        sources.extend(sorted(sess_dir.glob("*.jsonl")))
    return sources


def discover_tools(base_home: Path | None = None) -> list[dict[str, Any]]:
    """探测指定主目录（默认当前用户 $HOME）下各 Agent CLI 工具会话目录"""
    home = (base_home or Path.home()).expanduser()
    finders = {
        "antigravity": _find_antigravity_files,
        "pi": _find_pi_files,
        "claude_code": _find_claude_files,
        "grok": _find_grok_dirs,
        "deepseek_dsh": _find_dsh_files,
        "hermes": _find_hermes_sources,
    }
    results = []
    for pid in list_cli_platform_ids():
        items = finders[pid](home)
        if pid == "grok":
            stat_files = [d / "chat_history.jsonl" for d in items if (d / "chat_history.jsonl").exists()]
        else:
            stat_files = items
        root_candidates = [home / r for r in CLI_TOOL_SPECS[pid]["rel_paths"]]
        existing_root = next((str(p) for p in root_candidates if p.exists()), str(root_candidates[0]))
        results.append(
            {
                "platform": pid,
                "detected": len(items) > 0,
                "root_path": existing_root,
                "session_count": len(items),
                "total_bytes": _dir_size(stat_files),
                "latest_mtime": _latest_mtime(stat_files),
                "zstd_available": _has_zstd() if pid == "deepseek_dsh" else True,
            }
        )
    return results


def _has_zstd() -> bool:
    try:
        import zstandard  # noqa: F401
        return True
    except Exception:
        return bool(shutil.which("zstd"))


def _read_zstd_text(path: Path) -> str:
    try:
        import zstandard as zstd

        dctx = zstd.ZstdDecompressor()
        with open(path, "rb") as fh:
            data = dctx.decompress(fh.read(), max_output_size=64 * 1024 * 1024)
        return data.decode("utf-8", errors="replace")
    except ImportError:
        out = subprocess.check_output(["zstd", "-dc", str(path)], stderr=subprocess.DEVNULL)
        return out.decode("utf-8", errors="replace")


# ============================================================
# 各工具解析器（严格只读、凭证白名单排除）
# ============================================================

def _load_antigravity_summaries(base_home: Path) -> dict[str, dict[str, Any]]:
    meta: dict[str, dict[str, Any]] = {}
    for rel in (
        ".gemini/antigravity-cli/conversation_summaries.db",
        ".gemini/antigravity/conversation_summaries.db",
    ):
        db = base_home / rel
        if not db.exists():
            continue
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT conversation_id, title, workspace_uris, project_id, agent_name, "
                "parent_conversation_id, nesting_depth, last_modified_time "
                "FROM conversation_summaries"
            ).fetchall()
            for r in rows:
                cid = str(r["conversation_id"])
                if cid not in meta:
                    meta[cid] = dict(r)
            conn.close()
        except Exception:
            pass
    return meta


def _parse_antigravity(path: Path, summaries: dict[str, dict[str, Any]]) -> ParsedSession | None:
    cid = path.parents[2].name
    st_mtime = path.stat().st_mtime
    turns: list[ParsedTurn] = []
    model = ""
    first_ts = 0.0
    last_ts = st_mtime
    first_ts_str = ""
    last_ts_str = datetime.fromtimestamp(st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    input_tokens = 0
    output_tokens = 0

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            etype = obj.get("type")
            ts, ts_str = _parse_ts(obj.get("created_at"), 0.0)
            if ts > 0:
                if first_ts == 0.0:
                    first_ts, first_ts_str = ts, ts_str
                last_ts, last_ts_str = ts, ts_str

            if etype == "USER_INPUT":
                content = str(obj.get("content") or "").strip()
                # 移除外层 XML 包装标签保留用户请求主体
                m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", content)
                if m:
                    content = m.group(1).strip()
                if content:
                    turns.append(ParsedTurn(role="user", text=content, timestamp=ts_str))
            elif etype == "PLANNER_RESPONSE":
                content = str(obj.get("content") or "").strip()
                m_name = str(obj.get("model") or "").strip()
                if m_name:
                    model = m_name
                input_tokens += int(obj.get("input_tokens") or 0)
                output_tokens += int(obj.get("output_tokens") or 0)
                t_list = []
                for tc in (obj.get("tool_calls") or []):
                    if isinstance(tc, dict):
                        tname = tc.get("name") or tc.get("tool") or "tool"
                        targs = tc.get("args")
                        if targs is None:
                            targs = tc.get("input")
                        if targs is None:
                            targs = tc.get("arguments")
                        t_list.append(_format_tool_summary(tname, targs))
                if content or t_list:
                    turns.append(ParsedTurn(role="model", text=content, tools=t_list, timestamp=ts_str))

    if not turns:
        return None

    sm = summaries.get(cid, {})
    title = str(sm.get("title") or "").strip() or _first_user_title(turns, cid)
    ws = str(sm.get("workspace_uris") or "").strip()
    project = ""
    if ws:
        try:
            ws_list = json.loads(ws) if ws.startswith("[") else [ws]
            if ws_list:
                p0 = str(ws_list[0]).replace("file://", "")
                project = unquote(p0)
        except Exception:
            project = ws.replace("file://", "")
    is_sub = bool(int(sm.get("nesting_depth") or 0) > 0 or sm.get("parent_conversation_id"))
    return ParsedSession(
        platform="antigravity",
        cid=cid,
        title=title,
        project=project,
        project_slug=normalize_project_slug(project),
        model=model,
        created_at=first_ts_str or last_ts_str,
        updated_at=last_ts_str,
        remote_timestamp=last_ts,
        turns=turns,
        is_subagent=is_sub,
        source_path=str(path),
        extra_meta={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "agent_name": sm.get("agent_name") or "",
        },
    )


def _parse_pi(path: Path) -> ParsedSession | None:
    st_mtime = path.stat().st_mtime
    cid = path.stem.split("_")[-1] if "_" in path.stem else path.stem
    project = ""
    title = ""
    model = ""
    first_ts = 0.0
    last_ts = st_mtime
    first_ts_str = ""
    last_ts_str = datetime.fromtimestamp(st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    turns: list[ParsedTurn] = []

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            etype = obj.get("type")
            ts, ts_str = _parse_ts(obj.get("timestamp"), 0.0)
            if ts > 0:
                if first_ts == 0.0:
                    first_ts, first_ts_str = ts, ts_str
                last_ts, last_ts_str = ts, ts_str

            if etype == "session":
                cid = str(obj.get("id") or cid)
                project = str(obj.get("cwd") or project)
            elif etype == "session_info":
                nm = str(obj.get("name") or "").strip()
                if nm:
                    title = nm
            elif etype == "model_change":
                mid = str(obj.get("modelId") or "").strip()
                if mid:
                    model = mid
            elif etype == "message":
                msg = obj.get("message") or {}
                role = str(msg.get("role") or "").lower()
                if role not in ("user", "assistant"):
                    continue
                if msg.get("model"):
                    model = str(msg.get("model"))
                text, tools = _extract_content_text(msg.get("content"))
                if text or tools:
                    turns.append(
                        ParsedTurn(
                            role="user" if role == "user" else "model",
                            text=text,
                            tools=tools,
                            timestamp=ts_str,
                        )
                    )

    if not turns:
        return None
    if not project:
        project = decode_encoded_cwd(path.parent.name)
    return ParsedSession(
        platform="pi",
        cid=cid,
        title=title or _first_user_title(turns, cid),
        project=project,
        project_slug=normalize_project_slug(project),
        model=model,
        created_at=first_ts_str or last_ts_str,
        updated_at=last_ts_str,
        remote_timestamp=last_ts,
        turns=turns,
        source_path=str(path),
    )


def _parse_claude_code(path: Path) -> ParsedSession | None:
    st_mtime = path.stat().st_mtime
    cid = path.stem
    project = ""
    git_branch = ""
    model = ""
    first_ts = 0.0
    last_ts = st_mtime
    first_ts_str = ""
    last_ts_str = datetime.fromtimestamp(st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    turns: list[ParsedTurn] = []

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            # 严格白名单：只解析 user / assistant，跳过 api-request-route 等调试记录
            etype = obj.get("type")
            if etype not in ("user", "assistant"):
                continue
            if obj.get("isSidechain"):
                continue
            if obj.get("sessionId"):
                cid = str(obj["sessionId"])
            if obj.get("cwd") and not project:
                project = str(obj["cwd"])
            if obj.get("gitBranch") and not git_branch:
                git_branch = str(obj["gitBranch"])
            ts, ts_str = _parse_ts(obj.get("timestamp"), 0.0)
            if ts > 0:
                if first_ts == 0.0:
                    first_ts, first_ts_str = ts, ts_str
                last_ts, last_ts_str = ts, ts_str

            msg = obj.get("message") or {}
            if not isinstance(msg, dict):
                continue
            if etype == "assistant" and msg.get("model"):
                model = str(msg.get("model"))
            text, tools = _extract_content_text(msg.get("content"))
            if text or tools:
                turns.append(
                    ParsedTurn(
                        role="user" if etype == "user" else "model",
                        text=text,
                        tools=tools,
                        timestamp=ts_str,
                    )
                )

    if not turns:
        return None
    if not project:
        project = decode_encoded_cwd(path.parent.name)
    return ParsedSession(
        platform="claude_code",
        cid=cid,
        title=_first_user_title(turns, cid),
        project=project,
        project_slug=normalize_project_slug(project),
        model=model,
        git_branch=git_branch,
        created_at=first_ts_str or last_ts_str,
        updated_at=last_ts_str,
        remote_timestamp=last_ts,
        turns=turns,
        source_path=str(path),
    )


def _parse_grok(session_dir: Path) -> ParsedSession | None:
    cid = session_dir.name
    summary_file = session_dir / "summary.json"
    chat_file = session_dir / "chat_history.jsonl"
    summary: dict[str, Any] = {}
    if summary_file.exists():
        try:
            summary = json.loads(summary_file.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            summary = {}

    st_mtime = chat_file.stat().st_mtime if chat_file.exists() else session_dir.stat().st_mtime
    c_ts, c_str = _parse_ts(summary.get("created_at"), 0.0)
    u_ts, u_str = _parse_ts(summary.get("updated_at") or summary.get("last_active_at"), st_mtime)
    title = str(summary.get("generated_title") or summary.get("session_summary") or "").strip()
    model = str(summary.get("current_model_id") or "").strip()
    project = decode_encoded_cwd(session_dir.parent.name)

    turns: list[ParsedTurn] = []
    if chat_file.exists():
        with open(chat_file, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                role = str(obj.get("type") or obj.get("role") or "").lower()
                if role in ("system", "reasoning"):
                    continue
                if role not in ("user", "assistant"):
                    continue
                text, tools = _extract_content_text(obj.get("content"))
                if obj.get("model_id"):
                    model = str(obj["model_id"])
                if text or tools:
                    turns.append(
                        ParsedTurn(
                            role="user" if role == "user" else "model",
                            text=text,
                            tools=tools,
                        )
                    )

    if not turns and not title:
        return None
    return ParsedSession(
        platform="grok",
        cid=cid,
        title=title or _first_user_title(turns, cid),
        project=project,
        project_slug=normalize_project_slug(project),
        model=model,
        created_at=c_str or u_str,
        updated_at=u_str,
        remote_timestamp=u_ts,
        turns=turns,
        source_path=str(chat_file if chat_file.exists() else session_dir),
    )


def _parse_dsh(path: Path) -> ParsedSession | None:
    if not _has_zstd():
        return None
    try:
        raw_text = _read_zstd_text(path)
    except Exception:
        return None

    st_mtime = path.stat().st_mtime
    cid = path.parent.name
    project = ""
    title = ""
    model = ""
    first_ts = 0.0
    last_ts = st_mtime
    first_ts_str = ""
    last_ts_str = datetime.fromtimestamp(st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    turns: list[ParsedTurn] = []

    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        etype = obj.get("type")
        ts, ts_str = _parse_ts(obj.get("time") or obj.get("createdAt"), 0.0)
        if ts > 0:
            if first_ts == 0.0:
                first_ts, first_ts_str = ts, ts_str
            last_ts, last_ts_str = ts, ts_str

        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        if etype == "session":
            cid = str(obj.get("id") or cid)
            project = str(obj.get("cwd") or project)
        elif etype == "session/title":
            t = str(data.get("title") or "").strip()
            if t:
                title = t
        elif etype == "model/selection":
            m = data.get("model") or data.get("modelId") or ""
            if m:
                model = str(m)
        elif etype == "user/message":
            text, tools = _extract_content_text(data.get("content"))
            if text or tools:
                turns.append(ParsedTurn(role="user", text=text, tools=tools, timestamp=ts_str))
        elif etype == "assistant/message":
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            text, tools = _extract_content_text(msg.get("content"))
            if not text and isinstance(data.get("stream"), list):
                parts = []
                for ev in data["stream"]:
                    ch = ev.get("chunk", {}) if isinstance(ev, dict) else {}
                    if isinstance(ch, dict) and ch.get("type") in ("text-delta", "text"):
                        parts.append(str(ch.get("text") or ch.get("delta") or ""))
                text = "".join(parts).strip()
            if text or tools:
                turns.append(ParsedTurn(role="model", text=text, tools=tools, timestamp=ts_str))

    if not turns:
        return None
    if not project:
        project = decode_encoded_cwd(path.parents[1].name)
    return ParsedSession(
        platform="deepseek_dsh",
        cid=cid,
        title=title or _first_user_title(turns, cid),
        project=project,
        project_slug=normalize_project_slug(project),
        model=model,
        created_at=first_ts_str or last_ts_str,
        updated_at=last_ts_str,
        remote_timestamp=last_ts,
        turns=turns,
        source_path=str(path),
    )


def _parse_hermes_source(path: Path) -> list[ParsedSession]:
    """兼容 Hermes Agent 的 state.db（SQLite 只读）与 sessions/*.jsonl"""
    sessions: list[ParsedSession] = []
    if path.suffix == ".jsonl":
        st_mtime = path.stat().st_mtime
        cid = path.stem
        turns: list[ParsedTurn] = []
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                role = str(obj.get("role") or "").lower()
                if role in ("user", "assistant"):
                    text, tools = _extract_content_text(obj.get("content"))
                    if text or tools:
                        turns.append(ParsedTurn(role="user" if role == "user" else "model", text=text, tools=tools))
        if turns:
            ts_str = datetime.fromtimestamp(st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            sessions.append(
                ParsedSession(
                    platform="hermes",
                    cid=cid,
                    title=_first_user_title(turns, cid),
                    project="",
                    project_slug="default",
                    created_at=ts_str,
                    updated_at=ts_str,
                    remote_timestamp=st_mtime,
                    turns=turns,
                    source_path=str(path),
                )
            )
        return sessions

    if path.suffix == ".db":
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "sessions" in tables and "messages" in tables:
                srows = conn.execute("SELECT * FROM sessions").fetchall()
                for s in srows:
                    sd = dict(s)
                    sid = str(sd.get("id") or sd.get("session_id") or "")
                    if not sid:
                        continue
                    mrows = conn.execute(
                        "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC", (sid,)
                    ).fetchall()
                    turns = []
                    for m in mrows:
                        md = dict(m)
                        role = str(md.get("role") or "").lower()
                        if role not in ("user", "assistant"):
                            continue
                        content = md.get("content") or ""
                        if isinstance(content, str) and content.strip():
                            turns.append(ParsedTurn(role="user" if role == "user" else "model", text=content.strip()))
                    if not turns:
                        continue
                    ts, ts_str = _parse_ts(sd.get("updated_at") or sd.get("created_at"), path.stat().st_mtime)
                    sessions.append(
                        ParsedSession(
                            platform="hermes",
                            cid=sid,
                            title=str(sd.get("title") or "").strip() or _first_user_title(turns, sid),
                            project=str(sd.get("cwd") or ""),
                            project_slug=normalize_project_slug(str(sd.get("cwd") or "")),
                            model=str(sd.get("model") or ""),
                            created_at=ts_str,
                            updated_at=ts_str,
                            remote_timestamp=ts,
                            turns=turns,
                            source_path=str(path),
                        )
                    )
            conn.close()
        except Exception:
            pass
    return sessions


def render_cli_markdown(session: ParsedSession, device: str) -> str:
    """将统一 ParsedSession 渲染为与看板兼容的标准 Markdown"""
    title_clean = redact_secrets(session.title).replace("\n", " ").strip()
    lines = [
        "---",
        f"platform: {session.platform}",
        f"device: {device}",
        f"project: {session.project}",
        f"project_slug: {session.project_slug}",
        f"cid: {session.cid}",
        f"title: {json.dumps(title_clean, ensure_ascii=False)}",
    ]
    if session.model:
        lines.append(f"model: {session.model}")
    if session.git_branch:
        lines.append(f"git_branch: {session.git_branch}")
    lines.extend(
        [
            f"created_at: {session.created_at}",
            f"updated_at: {session.updated_at}",
            f"turn_count: {sum(1 for t in session.turns if t.role == 'user')}",
            "---",
            "",
            f"# {title_clean}",
            "",
            f"- **平台**: `{session.platform}`",
            f"- **设备**: `{device}`",
        ]
    )
    if session.project:
        lines.append(f"- **项目**: `{session.project}`")
    if session.model:
        lines.append(f"- **模型**: `{session.model}`")
    lines.append(f"- **会话 ID**: `{session.cid}`")
    if session.updated_at:
        lines.append(f"- **更新时间**: `{session.updated_at}`")
    lines.extend(["", "---", ""])

    # 合并相邻纯工具调用 / 同角色 model turn，避免输出大量重复 `## model` 标题
    merged_turns: list[ParsedTurn] = []
    for turn in session.turns:
        if (
            turn.role == "model"
            and merged_turns
            and merged_turns[-1].role == "model"
            and (not turn.text or not merged_turns[-1].text)
        ):
            prev = merged_turns[-1]
            if turn.tools:
                prev.tools.extend(turn.tools)
            if turn.text:
                prev.text = (prev.text + "\n\n" + turn.text).strip() if prev.text else turn.text
            continue
        merged_turns.append(
            ParsedTurn(
                role=turn.role,
                text=turn.text,
                tools=list(turn.tools),
                timestamp=turn.timestamp,
            )
        )

    for turn in merged_turns:
        heading = "## user" if turn.role == "user" else "## model"
        lines.append(heading)
        lines.append("")
        if turn.tools:
            one_line = _format_tools_one_line(turn.tools)
            if one_line:
                lines.append(one_line)
                lines.append("")
        if turn.text:
            body = redact_secrets(turn.text)
            if len(body) > MAX_TOOL_OUTPUT_CHARS * 6:
                body = body[: MAX_TOOL_OUTPUT_CHARS * 6] + "\n\n_(正文过长已截断)_"
            lines.append(body)
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _ensure_cli_account(platform: str, device: str) -> int:
    acc_name = f"{platform}:{device}"
    now = now_str()
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM accounts WHERE name = ?", (acc_name,)).fetchone()
        if row:
            return int(row["id"])
        cur = conn.execute(
            """
            INSERT INTO accounts (
                platform, name, email, enabled, cookie_path, cookie_count,
                cookie_status, cookie_message, created_at, updated_at
            ) VALUES (?, ?, ?, 1, '', 0, 'valid', ?, ?, ?)
            """,
            (platform, acc_name, f"device:{device}", "本地/SSH 会话来源（无需 Cookie）", now, now),
        )
        return int(cur.lastrowid)


def _content_hash(md: str) -> str:
    return hashlib.sha256(md.encode("utf-8")).hexdigest()[:16]


def _collect_sessions_for_platform(platform: str, base_home: Path) -> list[ParsedSession]:
    sessions: list[ParsedSession] = []
    if platform == "antigravity":
        summaries = _load_antigravity_summaries(base_home)
        for p in _find_antigravity_files(base_home):
            s = _parse_antigravity(p, summaries)
            if s:
                sessions.append(s)
    elif platform == "pi":
        for p in _find_pi_files(base_home):
            s = _parse_pi(p)
            if s:
                sessions.append(s)
    elif platform == "claude_code":
        for p in _find_claude_files(base_home):
            s = _parse_claude_code(p)
            if s:
                sessions.append(s)
    elif platform == "grok":
        for d in _find_grok_dirs(base_home):
            s = _parse_grok(d)
            if s:
                sessions.append(s)
    elif platform == "deepseek_dsh":
        for p in _find_dsh_files(base_home):
            s = _parse_dsh(p)
            if s:
                sessions.append(s)
    elif platform == "hermes":
        for p in _find_hermes_sources(base_home):
            sessions.extend(_parse_hermes_source(p))
    return sessions


def import_cli_sessions(
    base_home: Path | None = None,
    device: str = "local",
    platforms: list[str] | None = None,
    trigger_type: str = "manual",
) -> dict[str, Any]:
    """一键导入 + 增量同步指定主目录下各 Agent CLI 工具会话"""
    if not _cli_sync_lock.acquire(blocking=False):
        return {"ok": False, "error": "已有 Agent CLI 导入任务正在运行"}

    home = (base_home or Path.home()).expanduser()
    device_slug = safe_slug(device, fallback="local", max_len=32)
    valid_ids = list_cli_platform_ids()
    target_platforms = [p for p in (platforms or valid_ids) if p in valid_ids]
    storage_root = Path(get_setting("storage_root", str(DEFAULT_STORAGE_ROOT))).expanduser().resolve()

    summary: dict[str, Any] = {
        "ok": True,
        "device": device_slug,
        "total_found": 0,
        "added": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped_blocklist": 0,
        "failed": 0,
        "per_platform": {},
    }

    try:
        for pid in target_platforms:
            started_at = now_str()
            acc_id = _ensure_cli_account(pid, device_slug)
            blocklist = get_blocklisted_cids(pid, acc_id)
            p_found = p_add = p_upd = p_unch = p_blk = p_fail = 0
            err_msg = ""

            with get_conn() as conn:
                run_cur = conn.execute(
                    """
                    INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at)
                    VALUES (?, ?, ?, ?, 'running', ?)
                    """,
                    (pid, acc_id, f"{pid}:{device_slug}", trigger_type, started_at),
                )
                run_id = int(run_cur.lastrowid)

            try:
                parsed_list = _collect_sessions_for_platform(pid, home)
                p_found = len(parsed_list)
                for sess in parsed_list:
                    try:
                        if sess.cid.lower() in blocklist:
                            p_blk += 1
                            continue
                        md = render_cli_markdown(sess, device_slug)
                        chash = _content_hash(md)
                        user_turns = sum(1 for t in sess.turns if t.role == "user")
                        turn_count = max(user_turns, 1 if sess.turns else 0)
                        conv_date = (sess.updated_at or sess.created_at or now_str())[:10]
                        title_safe = safe_slug(sess.title, fallback="session", max_len=40)
                        fname = f"{conv_date}_{title_safe}_{sess.cid[-8:]}.md"
                        out_dir = storage_root / pid / device_slug / sess.project_slug
                        out_dir.mkdir(parents=True, exist_ok=True)
                        out_file = out_dir / fname

                        extra = {
                            **sess.extra_meta,
                            "device": device_slug,
                            "project": sess.project,
                            "project_slug": sess.project_slug,
                            "model": sess.model,
                            "git_branch": sess.git_branch,
                            "content_hash": chash,
                            "is_subagent": sess.is_subagent,
                            "has_model_reply": any(t.role == "model" and t.text for t in sess.turns),
                        }
                        extra_json = json.dumps(extra, ensure_ascii=False)

                        with get_conn() as conn:
                            existing = conn.execute(
                                "SELECT id, remote_timestamp, file_path, extra_meta, deleted_at FROM conversations WHERE account_id = ? AND cid = ?",
                                (acc_id, sess.cid),
                            ).fetchone()

                        if existing:
                            if existing["deleted_at"]:
                                p_blk += 1
                                continue
                            old_hash = ""
                            try:
                                old_hash = json.loads(existing["extra_meta"] or "{}").get("content_hash", "")
                            except Exception:
                                old_hash = ""
                            old_fp = Path(existing["file_path"]) if existing["file_path"] else None
                            if old_hash == chash and old_fp and old_fp.exists():
                                p_unch += 1
                                continue
                            out_file.write_text(md, encoding="utf-8")
                            # 若文件名变更，删除旧文件
                            if old_fp and old_fp.exists() and old_fp.resolve() != out_file.resolve():
                                try:
                                    old_fp.unlink()
                                except OSError:
                                    pass
                            with get_conn() as conn:
                                conn.execute(
                                    """
                                    UPDATE conversations
                                    SET title = ?, remote_timestamp = ?, conv_date = ?, file_path = ?,
                                        turn_count = ?, change_status = 'updated', extra_meta = ?, last_synced_at = ?
                                    WHERE id = ?
                                    """,
                                    (
                                        redact_secrets(sess.title),
                                        sess.remote_timestamp,
                                        conv_date,
                                        str(out_file),
                                        turn_count,
                                        extra_json,
                                        now_str(),
                                        existing["id"],
                                    ),
                                )
                            p_upd += 1
                        else:
                            out_file.write_text(md, encoding="utf-8")
                            now = now_str()
                            with get_conn() as conn:
                                conn.execute(
                                    """
                                    INSERT INTO conversations (
                                        platform, account_id, cid, title, is_pinned,
                                        remote_timestamp, conv_date, file_path, turn_count,
                                        change_status, extra_meta, first_synced_at, last_synced_at
                                    ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, 'new', ?, ?, ?)
                                    """,
                                    (
                                        pid,
                                        acc_id,
                                        sess.cid,
                                        redact_secrets(sess.title),
                                        sess.remote_timestamp,
                                        conv_date,
                                        str(out_file),
                                        turn_count,
                                        extra_json,
                                        now,
                                        now,
                                    ),
                                )
                            p_add += 1
                    except Exception as exc:
                        p_fail += 1
                        err_msg = str(exc)

                status = "success" if p_fail == 0 else ("partial" if (p_add + p_upd + p_unch) > 0 else "failed")
            except Exception as exc:
                status = "failed"
                err_msg = str(exc)

            finished_at = now_str()
            with get_conn() as conn:
                conn.execute(
                    """
                    UPDATE sync_runs
                    SET status = ?, finished_at = ?, total_found = ?, added_count = ?,
                        updated_count = ?, unchanged_count = ?, failed_count = ?, error_message = ?
                    WHERE id = ?
                    """,
                    (status, finished_at, p_found, p_add, p_upd, p_unch, p_fail, err_msg, run_id),
                )
                conn.execute(
                    "UPDATE accounts SET last_sync_at = ?, last_sync_status = ?, updated_at = ? WHERE id = ?",
                    (finished_at, status, finished_at, acc_id),
                )

            summary["per_platform"][pid] = {
                "found": p_found,
                "added": p_add,
                "updated": p_upd,
                "unchanged": p_unch,
                "skipped_blocklist": p_blk,
                "failed": p_fail,
                "status": status,
                "error": err_msg,
            }
            summary["total_found"] += p_found
            summary["added"] += p_add
            summary["updated"] += p_upd
            summary["unchanged"] += p_unch
            summary["skipped_blocklist"] += p_blk
            summary["failed"] += p_fail

        log_event(
            "INFO",
            "cli_sync",
            f"Agent CLI 导入完成 (device={device_slug}): found={summary['total_found']} add={summary['added']} upd={summary['updated']} unch={summary['unchanged']} fail={summary['failed']}",
            event_code="cli_import_done",
            event_params={"device": device_slug, "found": summary["total_found"], "added": summary["added"], "updated": summary["updated"], "unchanged": summary["unchanged"], "failed": summary["failed"]},
        )
        return summary
    finally:
        _cli_sync_lock.release()
