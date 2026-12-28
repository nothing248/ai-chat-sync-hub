"""版本信息与检查更新 API"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter

from app import __version__
from app.config import BASE_DIR

router = APIRouter(prefix="/api/version", tags=["version"])

CHANGELOG_FILE = BASE_DIR / "CHANGELOG.md"


def _parse_version(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", ver or "")
    return tuple(int(n) for n in nums[:3]) if nums else (0, 0, 0)


def _read_changelog() -> str:
    if not CHANGELOG_FILE.exists():
        return ""
    return CHANGELOG_FILE.read_text(encoding="utf-8", errors="replace")


@router.get("")
def get_version():
    changelog = _read_changelog()
    return {
        "name": "gemini-sync-dashboard",
        "version": __version__,
        "has_changelog": bool(changelog),
    }


@router.get("/changelog")
def get_changelog():
    return {
        "version": __version__,
        "changelog": _read_changelog(),
    }


@router.get("/check")
async def check_update() -> dict[str, Any]:
    """检查是否有新版本。

    默认不主动发起任何外部请求（遵守数据不出机器原则）；
    仅当用户显式配置 GSD_UPDATE_CHECK_URL（如 GitHub Releases API JSON）时才会请求。
    """
    check_url = os.environ.get("GSD_UPDATE_CHECK_URL", "").strip()
    if not check_url:
        return {
            "current_version": __version__,
            "latest_version": __version__,
            "has_update": False,
            "checked_remote": False,
            "message": "默认本地离线模式，未配置 GSD_UPDATE_CHECK_URL；未发起任何外部请求。",
        }

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(check_url, headers={"Accept": "application/json"})
            resp.raise_for_status()
            data = resp.json()
        latest = str(data.get("tag_name") or data.get("version") or "").lstrip("vV").strip()
        if not latest:
            return {
                "current_version": __version__,
                "latest_version": "",
                "has_update": False,
                "checked_remote": True,
                "message": "未在远程响应中找到版本号字段",
            }
        has_update = _parse_version(latest) > _parse_version(__version__)
        return {
            "current_version": __version__,
            "latest_version": latest,
            "has_update": has_update,
            "checked_remote": True,
            "release_url": data.get("html_url", ""),
            "message": f"发现新版本 v{latest}" if has_update else f"当前已是最新版本 v{__version__}",
        }
    except Exception as exc:
        return {
            "current_version": __version__,
            "latest_version": "",
            "has_update": False,
            "checked_remote": False,
            "error": str(exc),
            "message": f"检查更新失败: {exc}",
        }
