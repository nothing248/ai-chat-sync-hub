"""5. 存储设置 API"""
from __future__ import annotations

import io
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, set_settings
from app.logging_util import log_event

router = APIRouter(prefix="/api/storage", tags=["storage"])


class StorageUpdate(BaseModel):
    storage_root: str


def _get_storage_root() -> Path:
    settings = get_all_settings()
    return Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT)).expanduser().resolve()


def _dir_stats_and_tree(root: Path) -> tuple[int, int, list[dict[str, Any]]]:
    if not root.exists():
        return 0, 0, []
    total_size = 0
    total_files = 0
    tree: list[dict[str, Any]] = []

    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.is_dir():
            sub_dirs = sorted([d for d in child.iterdir() if d.is_dir()], key=lambda p: p.name)
            direct_files = sorted([f for f in child.iterdir() if f.is_file()], key=lambda p: p.name, reverse=True)
            if sub_dirs:
                for sd in sub_dirs:
                    files = sorted([f for f in sd.iterdir() if f.is_file()], key=lambda p: p.name, reverse=True)
                    dir_size = sum(f.stat().st_size for f in files)
                    total_size += dir_size
                    total_files += len(files)
                    tree.append(
                        {
                            "name": f"{child.name}/{sd.name}",
                            "type": "dir",
                            "file_count": len(files),
                            "size_bytes": dir_size,
                            "sample_files": [f.name for f in files[:8]],
                        }
                    )
            if direct_files:
                dir_size = sum(f.stat().st_size for f in direct_files)
                total_size += dir_size
                total_files += len(direct_files)
                tree.append(
                    {
                        "name": child.name,
                        "type": "dir",
                        "file_count": len(direct_files),
                        "size_bytes": dir_size,
                        "sample_files": [f.name for f in direct_files[:8]],
                    }
                )
        elif child.is_file():
            sz = child.stat().st_size
            total_size += sz
            total_files += 1
            tree.append(
                {
                    "name": child.name,
                    "type": "file",
                    "size_bytes": sz,
                }
            )
    return total_files, total_size, tree


@router.get("")
def get_storage_info():
    root = _get_storage_root()
    total_files, total_size, tree = _dir_stats_and_tree(root)
    return {
        "storage_root": str(root),
        "exists": root.exists(),
        "total_files": total_files,
        "total_size_bytes": total_size,
        "tree": tree,
    }


@router.put("")
def update_storage_root(payload: StorageUpdate):
    raw = payload.storage_root.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="存储根目录不能为空")
    target = Path(raw).expanduser().resolve()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无法创建或访问该目录: {exc}") from exc

    set_settings({"storage_root": str(target)})
    log_event("INFO", "storage", f"存储根目录已更新为: {target}", event_code="storage_root_updated", event_params={"path": str(target)})
    total_files, total_size, tree = _dir_stats_and_tree(target)
    return {
        "ok": True,
        "storage_root": str(target),
        "total_files": total_files,
        "total_size_bytes": total_size,
        "tree": tree,
    }


@router.get("/export")
def export_storage_zip():
    root = _get_storage_root()
    if not root.exists():
        raise HTTPException(status_code=404, detail="存储目录不存在")

    buf = io.BytesIO()
    file_count = 0
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in root.rglob("*"):
            if p.is_file():
                zf.write(p, arcname=str(p.relative_to(root)))
                file_count += 1
    buf.seek(0)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"gemini-exports-{ts}.zip"
    log_event("INFO", "storage", f"打包导出 {file_count} 个文件 -> {filename}", event_code="storage_exported", event_params={"count": file_count, "file": filename})
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
