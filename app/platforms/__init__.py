"""平台注册中心：模块化定义各 AI 平台元数据与能力"""
from __future__ import annotations

from typing import Any

PLATFORMS: dict[str, dict[str, Any]] = {
    "gemini": {
        "id": "gemini",
        "name": "Gemini",
        "short_name": "Gemini",
        "description": "Google Gemini 网页版对话同步（gemini.google.com）",
        "icon": "G",
        "color": "#2563eb",
        "source_kind": "web",
        "supports_sync": True,
        "supports_takeout": True,
        "supports_cookie_reuse": False,
        "cookie_hint": "使用 Gemini / .google.com 完整 JSON Cookie（支持 SNlM0e 检测）",
    },
    "ai_mode": {
        "id": "ai_mode",
        "name": "Google AI Mode",
        "short_name": "AI Mode",
        "description": "Google Search AI Mode 对话历史增量同步（AimThreadsService）",
        "icon": "A",
        "color": "#059669",
        "source_kind": "web",
        "supports_sync": True,
        "supports_takeout": True,
        "supports_cookie_reuse": True,
        "cookie_hint": "可与 Gemini 共用同一份 Google Cookie，同步前独立探活并限速防 429",
    },
    "chatgpt": {
        "id": "chatgpt",
        "name": "ChatGPT",
        "short_name": "ChatGPT",
        "description": "OpenAI ChatGPT 网页版对话同步与官方导出导入（chatgpt.com）",
        "icon": "◎",
        "color": "#10a37f",
        "source_kind": "web",
        "supports_sync": True,
        "supports_takeout": True,
        "supports_cookie_reuse": False,
        "cookie_hint": "使用 chatgpt.com 完整 JSON Cookie（含 __Secure-next-auth.session-token，推荐同时导出 cf_clearance）；若遇 Cloudflare 拦截可在同步页直接上传官方 Data Export ZIP / conversations.json",
    },
    "claude_web": {
        "id": "claude_web",
        "name": "Claude Web",
        "short_name": "Claude Web",
        "description": "Anthropic Claude 网页版对话同步与官方导出导入（claude.ai）",
        "icon": "✦",
        "color": "#c2410c",
        "source_kind": "web",
        "supports_sync": True,
        "supports_takeout": True,
        "supports_cookie_reuse": False,
        "cookie_hint": "主力推荐在同步页上传官方 Data Export（Settings → Privacy → Export Data）；如需在线增量同步，上传含 sessionKey 的 claude.ai Cookie",
    },
    "github": {
        "id": "github",
        "name": "GitHub",
        "short_name": "GitHub",
        "description": "GitHub 收藏仓库监听与 DeepWiki MCP Markdown 摘要落盘",
        "icon": "★",
        "color": "#24292f",
        "source_kind": "github_mcp",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "在工具内配置 GitHub Personal Access Token（仅本地 600 权限保存），自动监听收藏仓库并通过 DeepWiki MCP 获取摘要",
    },
    "webdav": {
        "id": "webdav",
        "name": "WebDAV",
        "short_name": "WebDAV",
        "description": "内置 WebDAV 服务端，供 Obsidian / Joplin / Logseq 等笔记工具同步落盘并纳入全局搜索",
        "icon": "W",
        "color": "#0284c7",
        "source_kind": "webdav_server",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "在页面配置同步目录并生成 WebDAV Endpoint 与 Basic Auth 凭证，填入笔记工具即可实时同步落盘并进入全局搜索",
    },
    "web_fetch": {
        "id": "web_fetch",
        "name": "Fetch",
        "short_name": "Fetch",
        "description": "聚合网址抓取（Jina / Firecrawl / AI 三协议 / Crawl4AI / Scrapling 清洗），质量门禁与批量 Markdown 落盘",
        "icon": "⇣",
        "color": "#0d9488",
        "source_kind": "web_fetch",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "在账户页按类型添加并排序 Fetch 账户，在同步页执行批量抓取与质量门禁，结果进入会话浏览与全局搜索",
    },
    "files": {
        "id": "files",
        "name": "Files",
        "short_name": "Files",
        "description": "本地文件摄入（MarkItDown 转换 PDF / DOCX / PPTX / XLSX / CSV / EPUB / HTML / ZIP 等为 Markdown）",
        "icon": "F",
        "color": "#6366f1",
        "source_kind": "local_files",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "在账户页创建文件库实例（支持多实例），在同步页拖拽或点击批量上传文件，原文件按 SHA-256 去重存储",
    },
    "antigravity": {
        "id": "antigravity",
        "name": "Antigravity",
        "short_name": "AGY",
        "description": "Antigravity CLI 本地会话（transcript_full.jsonl）",
        "icon": "Λ",
        "color": "#7c3aed",
        "source_kind": "local_cli",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "本地/SSH 只读发现 ~/.gemini/antigravity-cli/brain/，无需 Cookie",
    },
    "pi": {
        "id": "pi",
        "name": "Pi Agent",
        "short_name": "Pi",
        "description": "Pi CLI 本地会话（~/.pi/agent/sessions）",
        "icon": "π",
        "color": "#0891b2",
        "source_kind": "local_cli",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "本地/SSH 只读发现 ~/.pi/agent/sessions/，无需 Cookie",
    },
    "claude_code": {
        "id": "claude_code",
        "name": "Claude Code",
        "short_name": "Claude",
        "description": "Claude Code CLI 本地会话（~/.claude/projects）",
        "icon": "C",
        "color": "#d97706",
        "source_kind": "local_cli",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "本地/SSH 只读发现 ~/.claude/projects/（严格白名单），无需 Cookie",
    },
    "grok": {
        "id": "grok",
        "name": "Grok CLI",
        "short_name": "Grok",
        "description": "Grok CLI 本地会话（~/.grok/sessions）",
        "icon": "X",
        "color": "#111827",
        "source_kind": "local_cli",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "本地/SSH 只读发现 ~/.grok/sessions/，无需 Cookie",
    },
    "deepseek_dsh": {
        "id": "deepseek_dsh",
        "name": "DeepSeek DSH",
        "short_name": "DSH",
        "description": "DeepSeek Harness 本地会话（.jsonl.zstd）",
        "icon": "D",
        "color": "#1d4ed8",
        "source_kind": "local_cli",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "本地/SSH 只读发现 ~/.dsh/sessions/（自动 zstd 解压），无需 Cookie",
    },
    "hermes": {
        "id": "hermes",
        "name": "Hermes Agent",
        "short_name": "Hermes",
        "description": "Hermes Agent 本地会话（~/.hermes/state.db / sessions）",
        "icon": "H",
        "color": "#db2777",
        "source_kind": "local_cli",
        "supports_sync": True,
        "supports_takeout": False,
        "supports_cookie_reuse": False,
        "cookie_hint": "本地/SSH 只读发现 ~/.hermes/（SQLite/JSONL），无需 Cookie",
    },
}

DEFAULT_PLATFORM = "gemini"


def is_valid_platform(platform: str | None) -> bool:
    return bool(platform and platform in PLATFORMS)


def is_cli_platform(platform: str | None) -> bool:
    return bool(platform and PLATFORMS.get(platform, {}).get("source_kind") == "local_cli")


def list_cli_platform_ids() -> list[str]:
    return [pid for pid, meta in PLATFORMS.items() if meta.get("source_kind") == "local_cli"]


def normalize_platform(platform: str | None) -> str:
    p = (platform or DEFAULT_PLATFORM).strip().lower()
    return p if p in PLATFORMS else DEFAULT_PLATFORM


def list_platform_defs() -> list[dict[str, Any]]:
    return [dict(v) for v in PLATFORMS.values()]
