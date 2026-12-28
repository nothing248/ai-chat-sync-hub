"""内置 WebDAV 服务端路由：/webdav/{slug}/{path}

独立使用 HTTP Basic Auth 校验 endpoint 凭证，兼容 Obsidian / Joplin / Logseq / curl / rclone。
写入/移动/复制/删除 Markdown 或文本笔记时会实时同步更新 conversations 索引以进入全局搜索。
"""
from __future__ import annotations

import asyncio
import base64
import email.utils
import hashlib
import hmac
import mimetypes
import shutil
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from fastapi import APIRouter, Request, Response

from app.db import get_conn, now_str
from app.logging_util import log_event
from app.platforms.webdav_notes import (
    MAX_UPLOAD_BYTES,
    index_note_file,
    remove_note_index,
    safe_resolve_child,
    verify_password,
)

router = APIRouter(prefix="/webdav", tags=["webdav-server"])

ALLOWED_METHODS = "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, PROPFIND, PROPPATCH, COPY, MOVE, LOCK, UNLOCK"
MAX_PROPFIND_DEPTH = 16

# 进程内 Basic Auth 短时缓存：仅存 SHA-256 摘要，避免每次请求阻塞执行 PBKDF2
_AUTH_CACHE_TTL = 300.0
_AUTH_CACHE_MAX = 256
_AUTH_CACHE_LOCK = threading.Lock()
_AUTH_CACHE: dict[tuple[str, str, str, str], tuple[str, float]] = {}

# last_access_at / last_write_at 写库节流间隔（秒），降低高并发上传时的 SQLite 写锁竞争
_ACCESS_UPDATE_INTERVAL = 5.0
_WRITE_UPDATE_INTERVAL = 5.0
_LAST_ACCESS_WRITE: dict[int, float] = {}
_LAST_WRITE_UPDATE: dict[int, float] = {}


def _touch_last_write_throttled(ep_id: int) -> None:
    now_m = time.monotonic()
    if (now_m - _LAST_WRITE_UPDATE.get(ep_id, 0.0)) < _WRITE_UPDATE_INTERVAL:
        return
    _LAST_WRITE_UPDATE[ep_id] = now_m
    try:
        with get_conn() as conn:
            conn.execute(
                "UPDATE webdav_endpoints SET last_write_at = ?, updated_at = ? WHERE id = ?",
                (now_str(), now_str(), ep_id),
            )
    except Exception:
        pass


def _auth_challenge(realm: str = "WebDAV Notes") -> Response:
    return Response(
        status_code=401,
        content="Unauthorized",
        headers={"WWW-Authenticate": f'Basic realm="{realm}", charset="UTF-8"'},
    )


def _verify_password_cached(
    slug: str,
    username: str,
    password: str,
    expected_hash: str,
    salt: str,
) -> bool | None:
    """命中缓存返回 True/False，未命中返回 None。仅比对 SHA-256 摘要，不存明文密码。"""
    key = (slug, username, expected_hash, salt)
    digest = hashlib.sha256(password.encode("utf-8")).hexdigest()
    now_m = time.monotonic()
    with _AUTH_CACHE_LOCK:
        entry = _AUTH_CACHE.get(key)
        if not entry:
            return None
        cached_digest, expire_at = entry
        if now_m >= expire_at:
            _AUTH_CACHE.pop(key, None)
            return None
        return hmac.compare_digest(digest, cached_digest)


def _store_password_cache(
    slug: str,
    username: str,
    password: str,
    expected_hash: str,
    salt: str,
) -> None:
    key = (slug, username, expected_hash, salt)
    digest = hashlib.sha256(password.encode("utf-8")).hexdigest()
    now_m = time.monotonic()
    with _AUTH_CACHE_LOCK:
        if len(_AUTH_CACHE) >= _AUTH_CACHE_MAX:
            expired = [k for k, (_, exp) in _AUTH_CACHE.items() if now_m >= exp]
            for k in expired:
                _AUTH_CACHE.pop(k, None)
            if len(_AUTH_CACHE) >= _AUTH_CACHE_MAX:
                _AUTH_CACHE.clear()
        _AUTH_CACHE[key] = (digest, now_m + _AUTH_CACHE_TTL)


async def _authenticate_endpoint(request: Request, slug: str) -> dict[str, Any] | Response:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM webdav_endpoints WHERE slug = ? AND enabled = 1",
            (slug,),
        ).fetchone()
    if not row:
        return Response(status_code=404, content="WebDAV endpoint not found")

    ep = dict(row)
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("basic "):
        return _auth_challenge()

    try:
        decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
        username, password = decoded.split(":", 1)
    except Exception:
        return _auth_challenge()

    user_ok = hmac.compare_digest(username, ep["username"])
    if not user_ok:
        return _auth_challenge()

    cached_ok = _verify_password_cached(slug, username, password, ep["password_hash"], ep["password_salt"])
    if cached_ok is None:
        pw_ok = await asyncio.to_thread(verify_password, password, ep["password_hash"], ep["password_salt"])
        if pw_ok:
            _store_password_cache(slug, username, password, ep["password_hash"], ep["password_salt"])
    else:
        pw_ok = cached_ok

    if not pw_ok:
        return _auth_challenge()

    ep_id = int(ep["id"])
    now_m = time.monotonic()
    last_w = _LAST_ACCESS_WRITE.get(ep_id, 0.0)
    if (now_m - last_w) >= _ACCESS_UPDATE_INTERVAL:
        _LAST_ACCESS_WRITE[ep_id] = now_m
        with get_conn() as conn:
            conn.execute(
                "UPDATE webdav_endpoints SET last_access_at = ? WHERE id = ?",
                (now_str(), ep_id),
            )
    return ep


def _http_date(ts: float) -> str:
    return email.utils.formatdate(ts, usegmt=True)


def _iso_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _etag_for_stat(st) -> str:
    return f'"{st.st_size:x}-{int(st.st_mtime_ns):x}"'


def _href_for_rel(slug: str, rel_posix: str, is_dir: bool) -> str:
    prefix = f"/webdav/{quote(slug, safe='')}"
    if not rel_posix or rel_posix == ".":
        return prefix + "/"
    encoded = "/".join(quote(part, safe="") for part in rel_posix.split("/") if part)
    return f"{prefix}/{encoded}/" if is_dir else f"{prefix}/{encoded}"


def _build_propfind_xml(slug: str, root_dir: Path, target: Path, depth_header: str) -> bytes:
    d_lower = (depth_header or "1").strip().lower()
    if d_lower == "0":
        max_depth = 0
    elif d_lower == "infinity":
        max_depth = MAX_PROPFIND_DEPTH
    else:
        try:
            max_depth = max(0, min(int(d_lower), MAX_PROPFIND_DEPTH))
        except ValueError:
            max_depth = 1

    ET.register_namespace("D", "DAV:")
    multistatus = ET.Element("{DAV:}multistatus")

    def add_entry(path: Path) -> None:
        st = path.stat()
        is_dir = path.is_dir()
        rel = "" if path == root_dir else path.relative_to(root_dir).as_posix()
        href_val = _href_for_rel(slug, rel, is_dir)

        resp_el = ET.SubElement(multistatus, "{DAV:}response")
        href_el = ET.SubElement(resp_el, "{DAV:}href")
        href_el.text = href_val

        propstat_el = ET.SubElement(resp_el, "{DAV:}propstat")
        prop_el = ET.SubElement(propstat_el, "{DAV:}prop")

        display_el = ET.SubElement(prop_el, "{DAV:}displayname")
        display_el.text = slug if path == root_dir else path.name

        res_type_el = ET.SubElement(prop_el, "{DAV:}resourcetype")
        if is_dir:
            ET.SubElement(res_type_el, "{DAV:}collection")

        cdate_el = ET.SubElement(prop_el, "{DAV:}creationdate")
        cdate_el.text = _iso_date(st.st_ctime)

        lm_el = ET.SubElement(prop_el, "{DAV:}getlastmodified")
        lm_el.text = _http_date(st.st_mtime)

        etag_el = ET.SubElement(prop_el, "{DAV:}getetag")
        etag_el.text = _etag_for_stat(st)

        if not is_dir:
            len_el = ET.SubElement(prop_el, "{DAV:}getcontentlength")
            len_el.text = str(st.st_size)
            ctype, _ = mimetypes.guess_type(path.name)
            ct_el = ET.SubElement(prop_el, "{DAV:}getcontenttype")
            ct_el.text = ctype or ("text/markdown; charset=utf-8" if path.suffix.lower() == ".md" else "application/octet-stream")

        status_el = ET.SubElement(propstat_el, "{DAV:}status")
        status_el.text = "HTTP/1.1 200 OK"

    def walk(cur: Path, level: int) -> None:
        add_entry(cur)
        if not cur.is_dir() or level >= max_depth:
            return
        try:
            children = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        for child in children:
            if child.is_symlink():
                try:
                    if not child.resolve().is_relative_to(root_dir):
                        continue
                except OSError:
                    continue
            walk(child, level + 1)

    walk(target, 0)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(multistatus, encoding="utf-8")


def _parse_destination(dest_header: str, slug: str, root_dir: Path) -> Path | None:
    if not dest_header:
        return None
    parsed = urlparse(dest_header)
    raw_path = unquote(parsed.path if parsed.scheme else dest_header)
    prefix = f"/webdav/{slug}"
    if raw_path == prefix:
        rel = ""
    elif raw_path.startswith(prefix + "/"):
        rel = raw_path[len(prefix) + 1 :]
    else:
        return None
    return safe_resolve_child(root_dir, rel)


async def _handle_webdav(request: Request, slug: str, rel_path: str) -> Response:
    method = request.method.upper()
    if method == "OPTIONS":
        return Response(
            status_code=200,
            headers={
                "Allow": ALLOWED_METHODS,
                "DAV": "1, 2",
                "MS-Author-Via": "DAV",
            },
        )

    auth_res = await _authenticate_endpoint(request, slug)
    if isinstance(auth_res, Response):
        return auth_res
    ep = auth_res

    root_dir = Path(ep["root_dir"]).expanduser().resolve()
    root_dir.mkdir(parents=True, exist_ok=True)
    account_id = int(ep["account_id"])
    allow_write = bool(ep.get("allow_write", 1))

    try:
        target = safe_resolve_child(root_dir, unquote(rel_path))
    except ValueError:
        return Response(status_code=403, content="Forbidden path")

    if method == "PROPFIND":
        if not target.exists():
            return Response(status_code=404, content="Not Found")
        xml_bytes = _build_propfind_xml(slug, root_dir, target, request.headers.get("depth", "1"))
        return Response(
            status_code=207,
            content=xml_bytes,
            media_type="application/xml; charset=utf-8",
            headers={"DAV": "1, 2"},
        )

    if method == "PROPPATCH":
        if not target.exists():
            return Response(status_code=404, content="Not Found")
        href_val = _href_for_rel(
            slug,
            "" if target == root_dir else target.relative_to(root_dir).as_posix(),
            target.is_dir(),
        )
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:multistatus xmlns:D="DAV:"><D:response>'
            f"<D:href>{href_val}</D:href>"
            "<D:propstat><D:prop/><D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
            "</D:response></D:multistatus>"
        )
        return Response(status_code=207, content=body, media_type="application/xml; charset=utf-8")

    if method in ("GET", "HEAD"):
        if not target.exists():
            return Response(status_code=404, content="Not Found")
        if target.is_dir():
            if method == "HEAD":
                return Response(status_code=200, media_type="text/plain; charset=utf-8")
            entries = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())
            return Response(status_code=200, content="\n".join(entries), media_type="text/plain; charset=utf-8")
        st = target.stat()
        ctype, _ = mimetypes.guess_type(target.name)
        media = ctype or ("text/markdown; charset=utf-8" if target.suffix.lower() == ".md" else "application/octet-stream")
        headers = {
            "ETag": _etag_for_stat(st),
            "Last-Modified": _http_date(st.st_mtime),
            "Content-Length": str(st.st_size),
        }
        if method == "HEAD":
            return Response(status_code=200, media_type=media, headers=headers)
        return Response(status_code=200, content=target.read_bytes(), media_type=media, headers=headers)

    if not allow_write and method in ("PUT", "MKCOL", "DELETE", "MOVE", "COPY", "LOCK", "UNLOCK"):
        return Response(status_code=403, content="Read-only WebDAV endpoint")

    if method == "PUT":
        if target == root_dir or target.is_dir():
            return Response(status_code=405, content="Cannot PUT to a collection")
        cl = request.headers.get("content-length")
        if cl:
            try:
                if int(cl) > MAX_UPLOAD_BYTES:
                    return Response(status_code=413, content="Payload too large")
            except ValueError:
                pass
        data = await request.body()
        if len(data) > MAX_UPLOAD_BYTES:
            return Response(status_code=413, content="Payload too large")
        existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp_path.write_bytes(data)
            tmp_path.replace(target)
        except Exception as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            log_event(
                "ERROR",
                "webdav",
                f"WebDAV PUT failed for {rel_path}: {exc}",
                event_code="webdav_put_failed",
                event_params={"path": rel_path[:120], "error": str(exc)[:180]},
            )
            raise
        try:
            await asyncio.to_thread(index_note_file, account_id, root_dir, target)
        except Exception as exc:
            log_event(
                "WARNING",
                "webdav",
                f"WebDAV file saved but indexing deferred for {rel_path}: {exc}",
                event_code="webdav_index_deferred",
                event_params={"path": rel_path[:120], "error": str(exc)[:180]},
            )
        _touch_last_write_throttled(int(ep["id"]))
        st = target.stat()
        return Response(
            status_code=204 if existed else 201,
            headers={"ETag": _etag_for_stat(st), "Last-Modified": _http_date(st.st_mtime)},
        )

    if method == "MKCOL":
        if target.exists():
            return Response(status_code=405, content="Collection already exists")
        if not target.parent.exists():
            return Response(status_code=409, content="Parent collection missing")
        target.mkdir(parents=False, exist_ok=True)
        return Response(status_code=201)

    if method == "DELETE":
        if target == root_dir:
            return Response(status_code=403, content="Cannot delete root collection")
        if not target.exists():
            return Response(status_code=404, content="Not Found")
        if target.is_dir():
            remove_note_index(account_id, root_dir, target, is_dir=True)
            shutil.rmtree(target)
        else:
            remove_note_index(account_id, root_dir, target, is_dir=False)
            target.unlink()
        with get_conn() as conn:
            conn.execute(
                "UPDATE webdav_endpoints SET last_write_at = ?, updated_at = ? WHERE id = ?",
                (now_str(), now_str(), ep["id"]),
            )
        return Response(status_code=204)

    if method in ("MOVE", "COPY"):
        if not target.exists():
            return Response(status_code=404, content="Not Found")
        dest = _parse_destination(request.headers.get("destination", ""), slug, root_dir)
        if dest is None:
            return Response(status_code=403, content="Invalid Destination")
        if dest == target:
            return Response(status_code=403, content="Source and destination are identical")
        overwrite = request.headers.get("overwrite", "T").upper() != "F"
        existed = dest.exists()
        if existed and not overwrite:
            return Response(status_code=412, content="Destination exists")
        dest.parent.mkdir(parents=True, exist_ok=True)

        if existed:
            if dest.is_dir():
                remove_note_index(account_id, root_dir, dest, is_dir=True)
                shutil.rmtree(dest)
            else:
                remove_note_index(account_id, root_dir, dest, is_dir=False)
                dest.unlink()

        if method == "MOVE":
            remove_note_index(account_id, root_dir, target, is_dir=target.is_dir())
            shutil.move(str(target), str(dest))
        else:
            if target.is_dir():
                shutil.copytree(str(target), str(dest))
            else:
                shutil.copy2(str(target), str(dest))

        if dest.is_dir():
            for child in dest.rglob("*"):
                if child.is_file():
                    index_note_file(account_id, root_dir, child)
        else:
            index_note_file(account_id, root_dir, dest)

        with get_conn() as conn:
            conn.execute(
                "UPDATE webdav_endpoints SET last_write_at = ?, updated_at = ? WHERE id = ?",
                (now_str(), now_str(), ep["id"]),
            )
        return Response(status_code=204 if existed else 201)

    if method == "LOCK":
        token = f"opaquelocktoken:{uuid.uuid4()}"
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:prop xmlns:D="DAV:"><D:lockdiscovery><D:activelock>'
            "<D:locktype><D:write/></D:locktype>"
            "<D:lockscope><D:exclusive/></D:lockscope>"
            "<D:depth>infinity</D:depth>"
            "<D:timeout>Second-3600</D:timeout>"
            f"<D:locktoken><D:href>{token}</D:href></D:locktoken>"
            "</D:activelock></D:lockdiscovery></D:prop>"
        )
        return Response(
            status_code=200,
            content=xml,
            media_type="application/xml; charset=utf-8",
            headers={"Lock-Token": f"<{token}>"},
        )

    if method == "UNLOCK":
        return Response(status_code=204)

    return Response(status_code=405, content="Method Not Allowed", headers={"Allow": ALLOWED_METHODS})


@router.api_route("/{slug}", methods=ALLOWED_METHODS.split(", "))
async def webdav_root(request: Request, slug: str):
    return await _handle_webdav(request, slug, "")


@router.api_route("/{slug}/{rel_path:path}", methods=ALLOWED_METHODS.split(", "))
async def webdav_resource(request: Request, slug: str, rel_path: str):
    return await _handle_webdav(request, slug, rel_path)
