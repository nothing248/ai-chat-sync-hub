"""Agent CLI 会话自动发现、一键导入与 SSH 远程拉取 API"""
from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.config import DATA_DIR
from app.db import get_conn, now_str
from app.logging_util import log_event
from app.platforms import list_cli_platform_ids
from app.platforms.cli_sync import (
    CLI_TOOL_SPECS,
    discover_tools,
    import_cli_sessions,
    safe_slug,
)

router = APIRouter(prefix="/api/cli", tags=["cli"])

STAGING_ROOT = DATA_DIR / "cli_staging"
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\-_:]+$")
_SAFE_USER_RE = re.compile(r"^[A-Za-z0-9._\-]+$")


class CliImportRequest(BaseModel):
    platforms: list[str] | None = None
    device: str = "local"


class RemoteHostPayload(BaseModel):
    name: str
    host: str
    port: int = 22
    username: str
    key_path: str = ""
    clear_key: bool = False
    enabled: bool = True


def _validate_remote_host(payload: RemoteHostPayload) -> None:
    name = payload.name.strip()
    host = payload.host.strip()
    username = payload.username.strip()
    if not name:
        raise HTTPException(status_code=400, detail="主机名称不能为空")
    if not host or not _SAFE_HOST_RE.match(host):
        raise HTTPException(status_code=400, detail="主机地址格式不合法")
    if not username or not _SAFE_USER_RE.match(username):
        raise HTTPException(status_code=400, detail="SSH 用户名格式不合法")
    if not (1 <= int(payload.port) <= 65535):
        raise HTTPException(status_code=400, detail="端口范围必须在 1-65535 之间")
    kp = payload.key_path.strip()
    if kp:
        expanded = Path(kp).expanduser()
        if not expanded.exists() or not expanded.is_file():
            raise HTTPException(status_code=400, detail=f"私钥文件不存在：{kp}")


def _ssh_base_args(host_row: dict[str, Any]) -> list[str]:
    args = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10",
        "-p", str(int(host_row["port"])),
    ]
    kp = (host_row.get("key_path") or "").strip()
    if kp:
        args.extend(["-i", str(Path(kp).expanduser())])
    args.append(f"{host_row['username']}@{host_row['host']}")
    return args


def _ssh_rsh_string(host_row: dict[str, Any]) -> str:
    parts = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10",
        "-p", str(int(host_row["port"])),
    ]
    kp = (host_row.get("key_path") or "").strip()
    if kp:
        parts.extend(["-i", str(Path(kp).expanduser())])
    return " ".join(shlex.quote(p) for p in parts)


def _get_host_or_404(host_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cli_remote_hosts WHERE id = ?", (host_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="远程主机不存在")
    return dict(row)


def _probe_remote_host(host_row: dict[str, Any]) -> dict[str, Any]:
    """通过 SSH 只读探测远端各 Agent CLI 工具目录存在性与文件计数"""
    if not shutil.which("ssh"):
        raise HTTPException(status_code=500, detail="当前环境未安装 ssh 客户端")

    probe_script = r"""
import json, os, pathlib
home = pathlib.Path.home()
specs = {
  "antigravity": [".gemini/antigravity-cli/brain", ".gemini/antigravity/brain"],
  "pi": [".pi/agent/sessions"],
  "claude_code": [".claude/projects"],
  "grok": [".grok/sessions"],
  "deepseek_dsh": [".dsh/sessions"],
  "hermes": [".hermes/sessions", ".hermes"],
}
out = []
for pid, rels in specs.items():
  cnt = 0
  found_path = ""
  for r in rels:
    p = home / r
    if not p.exists():
      continue
    if not found_path:
      found_path = str(p)
    if pid == "antigravity":
      for c in p.iterdir():
        if c.is_dir() and ((c / ".system_generated/logs/transcript_full.jsonl").exists() or (c / ".system_generated/logs/transcript.jsonl").exists()):
          cnt += 1
    elif pid == "pi":
      cnt += len(list(p.glob("*/*.jsonl")))
    elif pid == "claude_code":
      cnt += len(list(p.glob("*/*.jsonl")))
    elif pid == "grok":
      for c in p.iterdir():
        if c.is_dir():
          for s in c.iterdir():
            if s.is_dir() and ((s / "chat_history.jsonl").exists() or (s / "summary.json").exists()):
              cnt += 1
    elif pid == "deepseek_dsh":
      cnt += len(list(p.glob("*/*/session.v4.jsonl.zstd")))
    elif pid == "hermes":
      if p.name == "sessions":
        cnt += len(list(p.glob("*.jsonl")))
      elif (p / "state.db").exists():
        cnt += 1
  out.append({"platform": pid, "detected": cnt > 0, "root_path": found_path, "session_count": cnt})
print(json.dumps({"home": str(home), "tools": out}))
"""
    cmd = _ssh_base_args(host_row) + ["python3 -"]
    try:
        proc = subprocess.run(
            cmd,
            input=probe_script,
            text=True,
            capture_output=True,
            timeout=25,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="SSH 连接超时")
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "SSH 探测失败").strip()
        raise HTTPException(status_code=502, detail=f"SSH 探测失败：{err[:300]}")
    try:
        data = json.loads(proc.stdout.strip())
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"远端返回解析失败：{exc}")
    return data


@router.get("/discover")
def api_discover_local():
    """自动发现本机各 Agent CLI 工具会话目录"""
    tools = discover_tools()
    total_sessions = sum(t["session_count"] for t in tools)
    detected_count = sum(1 for t in tools if t["detected"])
    return {
        "home": str(Path.home()),
        "detected_tools": detected_count,
        "total_sessions": total_sessions,
        "tools": tools,
    }


@router.post("/import")
def api_import_local(payload: CliImportRequest):
    """一键导入 + 增量同步本机各 Agent CLI 会话"""
    res = import_cli_sessions(
        base_home=Path.home(),
        device=payload.device or "local",
        platforms=payload.platforms,
        trigger_type="manual",
    )
    if not res.get("ok"):
        raise HTTPException(status_code=409, detail=res.get("error", "导入任务冲突"))
    return res


@router.get("/hosts")
def list_remote_hosts():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM cli_remote_hosts ORDER BY id ASC").fetchall()
    items = []
    for r in rows:
        d = dict(r)
        # 绝不暴露私钥内容，仅返回脱敏路径展示
        d["has_key"] = bool((d.get("key_path") or "").strip())
        try:
            d["last_probe"] = json.loads(d.pop("last_probe_json") or "{}")
        except Exception:
            d["last_probe"] = {}
        items.append(d)
    return {"items": items}


@router.post("/hosts")
def create_remote_host(payload: RemoteHostPayload):
    _validate_remote_host(payload)
    now = now_str()
    try:
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO cli_remote_hosts (
                    name, host, port, username, key_path, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.name.strip(),
                    payload.host.strip(),
                    int(payload.port),
                    payload.username.strip(),
                    payload.key_path.strip(),
                    1 if payload.enabled else 0,
                    now,
                    now,
                ),
            )
            host_id = int(cur.lastrowid)
    except Exception as exc:
        if "UNIQUE" in str(exc):
            raise HTTPException(status_code=409, detail="主机名称已存在")
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "id": host_id}


@router.put("/hosts/{host_id}")
def update_remote_host(host_id: int, payload: RemoteHostPayload):
    existing = _get_host_or_404(host_id)
    _validate_remote_host(payload)
    new_key = "" if payload.clear_key else (payload.key_path.strip() or existing.get("key_path") or "")
    now = now_str()
    try:
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE cli_remote_hosts
                SET name = ?, host = ?, port = ?, username = ?, key_path = ?, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    payload.name.strip(),
                    payload.host.strip(),
                    int(payload.port),
                    payload.username.strip(),
                    new_key,
                    1 if payload.enabled else 0,
                    now,
                    host_id,
                ),
            )
    except Exception as exc:
        if "UNIQUE" in str(exc):
            raise HTTPException(status_code=409, detail="主机名称已存在")
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "id": host_id}


@router.delete("/hosts/{host_id}")
def delete_remote_host(host_id: int):
    _get_host_or_404(host_id)
    with get_conn() as conn:
        conn.execute("DELETE FROM cli_remote_hosts WHERE id = ?", (host_id,))
    return {"ok": True}


@router.post("/hosts/{host_id}/probe")
def probe_remote_host(host_id: int):
    host_row = _get_host_or_404(host_id)
    probe = _probe_remote_host(host_row)
    now = now_str()
    with get_conn() as conn:
        conn.execute(
            "UPDATE cli_remote_hosts SET last_probe_at = ?, last_probe_json = ?, updated_at = ? WHERE id = ?",
            (now, json.dumps(probe, ensure_ascii=False), now, host_id),
        )
    return {"ok": True, "probe": probe, "probed_at": now}


@router.post("/hosts/{host_id}/sync")
def sync_remote_host(host_id: int):
    """通过 SSH rsync（白名单 + 凭证排除）增量拉取远程会话并入库"""
    if not shutil.which("rsync"):
        raise HTTPException(status_code=500, detail="当前环境未安装 rsync")

    host_row = _get_host_or_404(host_id)
    probe = _probe_remote_host(host_row)
    remote_home = probe.get("home") or ""
    if not remote_home:
        raise HTTPException(status_code=502, detail="无法获取远端用户主目录")

    host_slug = safe_slug(host_row["name"], fallback=f"host-{host_id}", max_len=32)
    staging_home = STAGING_ROOT / host_slug
    staging_home.mkdir(parents=True, exist_ok=True)
    try:
        STAGING_ROOT.chmod(0o700)
        staging_home.chmod(0o700)
    except OSError:
        pass

    rsh = _ssh_rsh_string(host_row)
    pulled_platforms: list[str] = []
    pull_errors: list[str] = []

    detected_map = {t["platform"]: t for t in probe.get("tools", []) if t.get("detected")}
    for pid in list_cli_platform_ids():
        if pid not in detected_map:
            continue
        spec = CLI_TOOL_SPECS[pid]
        rel_list = list(spec["rel_paths"])
        if spec.get("summary_db_rel"):
            rel_list.append(spec["summary_db_rel"])
        excludes = list(spec.get("excludes") or [])

        ok_any = False
        for rel in rel_list:
            # 仅拉取远端确实存在的相对路径，避免 rsync 因目录不存在报错
            if pid == "hermes" and rel == ".hermes":
                rel_src = f"{remote_home}/.hermes/state.db"
                dst = staging_home / ".hermes"
                dst.mkdir(parents=True, exist_ok=True)
                target_dst = str(dst / "state.db")
            else:
                rel_src = f"{remote_home}/{rel}"
                if rel.endswith(".db"):
                    dst = staging_home / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    target_dst = str(dst)
                else:
                    rel_src = rel_src.rstrip("/") + "/"
                    dst = staging_home / rel
                    dst.mkdir(parents=True, exist_ok=True)
                    target_dst = str(dst) + "/"

            # 先探测该子路径是否存在
            chk = subprocess.run(
                _ssh_base_args(host_row) + [f"test -e {shlex.quote(rel_src.rstrip('/'))}"],
                capture_output=True,
                timeout=15,
                shell=False,
            )
            if chk.returncode != 0:
                continue

            cmd = ["rsync", "-az", "--timeout=30", "-e", rsh]
            for ex in excludes:
                cmd.extend(["--exclude", ex])
            cmd.extend([f"{host_row['username']}@{host_row['host']}:{rel_src}", target_dst])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, shell=False)
                if proc.returncode == 0:
                    ok_any = True
                else:
                    pull_errors.append(f"{pid}:{rel}: {(proc.stderr or '').strip()[:120]}")
            except subprocess.TimeoutExpired:
                pull_errors.append(f"{pid}:{rel}: rsync timeout")

        if ok_any:
            pulled_platforms.append(pid)

    import_res = import_cli_sessions(
        base_home=staging_home,
        device=f"ssh-{host_slug}",
        platforms=pulled_platforms,
        trigger_type="ssh",
    ) if pulled_platforms else {
        "ok": True,
        "device": f"ssh-{host_slug}",
        "total_found": 0,
        "added": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped_blocklist": 0,
        "failed": 0,
        "per_platform": {},
    }

    now = now_str()
    status = "success" if not pull_errors and import_res.get("failed", 0) == 0 else "partial"
    msg = (
        f"拉取平台 {len(pulled_platforms)} 个 · 发现 {import_res.get('total_found', 0)} · "
        f"新增 {import_res.get('added', 0)} / 更新 {import_res.get('updated', 0)} / 未变 {import_res.get('unchanged', 0)}"
    )
    if pull_errors:
        msg += f" · 拉取告警: {'; '.join(pull_errors[:2])}"

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE cli_remote_hosts
            SET last_probe_at = ?, last_probe_json = ?, last_sync_at = ?,
                last_sync_status = ?, last_sync_message = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, json.dumps(probe, ensure_ascii=False), now, status, msg, now, host_id),
        )
    log_event("INFO", "cli_ssh", f"SSH 拉取完成 host={host_row['name']}: {msg}", event_code="cli_ssh_pulled", event_params={"host": host_row["name"], "detail": msg})
    return {
        "ok": True,
        "host": host_row["name"],
        "pulled_platforms": pulled_platforms,
        "pull_errors": pull_errors,
        "import_result": import_res,
        "message": msg,
    }
