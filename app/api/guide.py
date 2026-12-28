"""Cookie 获取引导与导出脚本下载 API"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

router = APIRouter(prefix="/api/guide", tags=["guide"])

EXPORT_SCRIPT = '''#!/usr/bin/env python3
"""本地导出 Gemini / AI Mode / ChatGPT 登录 Cookie 为 JSON 列表格式（全程本地运行，不上传任何数据）。

用法：
    uv run --with browser-cookie3 python export_gemini_cookies.py --platform gemini --browser chrome --output gemini-cookies.json
    uv run --with browser-cookie3 python export_gemini_cookies.py --platform chatgpt --browser chrome --output chatgpt-cookies.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="导出本机浏览器中的 Gemini / ChatGPT Cookie")
    parser.add_argument(
        "--platform",
        choices=["gemini", "chatgpt"],
        default="gemini",
        help="目标平台：gemini（同时适用于 AI Mode）或 chatgpt（默认 gemini）",
    )
    parser.add_argument(
        "--browser",
        choices=["chrome", "chromium", "edge", "firefox", "brave", "auto"],
        default="auto",
        help="要读取的浏览器类型（默认 auto）",
    )
    parser.add_argument(
        "--output",
        default="",
        help="输出 JSON 文件路径（默认按平台自动命名）",
    )
    args = parser.parse_args()

    try:
        import browser_cookie3
    except ImportError:
        print("缺少依赖 browser-cookie3，请先执行：", file=sys.stderr)
        print("  uv run --with browser-cookie3 python export_gemini_cookies.py --platform " + args.platform, file=sys.stderr)
        sys.exit(1)

    loaders = {
        "chrome": browser_cookie3.chrome,
        "chromium": browser_cookie3.chromium,
        "edge": browser_cookie3.edge,
        "firefox": browser_cookie3.firefox,
        "brave": browser_cookie3.brave,
        "auto": browser_cookie3.load,
    }

    if args.platform == "chatgpt":
        target_domain = "chatgpt.com"
        login_url = "https://chatgpt.com"
        default_out = "chatgpt-cookies.json"
        def _match(d: str) -> bool:
            dl = d.lower()
            return dl.endswith("chatgpt.com") or dl == "chatgpt.com" or dl.endswith("openai.com")
    else:
        target_domain = "google.com"
        login_url = "https://gemini.google.com/app"
        default_out = "gemini-cookies.json"
        def _match(d: str) -> bool:
            dl = d.lower()
            return dl.endswith("google.com") or dl == "gemini.google.com"

    jar = loaders[args.browser](domain_name=target_domain)
    cookies = []
    for c in jar:
        domain = c.domain or ""
        if _match(domain):
            cookies.append(
                {
                    "name": c.name,
                    "value": c.value,
                    "domain": domain,
                    "path": c.path or "/",
                    "secure": bool(c.secure),
                }
            )

    if not cookies:
        print(f"未找到 {target_domain} 相关 Cookie，请确认已在浏览器中登录 {login_url}", file=sys.stderr)
        sys.exit(1)

    out_path = Path(args.output or default_out).expanduser().resolve()
    out_path.write_text(json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass
    print(f"已导出 {len(cookies)} 条 [{args.platform}] Cookie 到: {out_path}（权限已设为 600）")
    print("请勿将此文件发送给他人或上传到公共仓库。")


if __name__ == "__main__":
    main()
'''


@router.get("/export-script")
def download_export_script():
    return PlainTextResponse(
        content=EXPORT_SCRIPT,
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="export_gemini_cookies.py"'},
    )


@router.get("/sample-format")
def sample_cookie_format():
    return {
        "format": "JSON array",
        "required_fields": ["name", "value", "domain"],
        "optional_fields": ["path", "secure"],
        "sample": [
            {
                "name": "__Secure-1PSID",
                "value": "<示例占位符，请勿填写此处>",
                "domain": ".google.com",
                "path": "/",
                "secure": True,
            },
            {
                "name": "SID",
                "value": "<示例占位符，请勿填写此处>",
                "domain": ".google.com",
                "path": "/",
                "secure": False,
            },
        ],
    }
