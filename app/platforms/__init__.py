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
        "supports_sync": True,
        "supports_takeout": True,
        "supports_cookie_reuse": True,
        "cookie_hint": "可与 Gemini 共用同一份 Google Cookie，同步前独立探活并限速防 429",
    },
}

DEFAULT_PLATFORM = "gemini"


def is_valid_platform(platform: str | None) -> bool:
    return bool(platform and platform in PLATFORMS)


def normalize_platform(platform: str | None) -> str:
    p = (platform or DEFAULT_PLATFORM).strip().lower()
    return p if p in PLATFORMS else DEFAULT_PLATFORM


def list_platform_defs() -> list[dict[str, Any]]:
    return [dict(v) for v in PLATFORMS.values()]
