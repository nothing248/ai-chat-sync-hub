"""FastAPI 应用入口"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api import (
    accounts,
    auth,
    backup,
    cli_sync,
    conversations,
    files_api,
    github_api,
    guide,
    logs,
    notify_api,
    overview,
    platforms,
    retrieval_api,
    search,
    storage,
    sync,
    takeout,
    trash,
    version,
    webdav_api,
    webdav_server,
    web_fetch_api,
)
from app.auth import SESSION_COOKIE_NAME, is_auth_enabled, is_password_configured, verify_session
from app.config import BIND_HOST, BIND_PORT, STATIC_DIR, ensure_dirs
from app.db import init_db
from app.logging_util import log_event, setup_logging
from app.scheduler import scheduler_loop


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_dirs()
    setup_logging()
    init_db()
    stop_event = asyncio.Event()
    sched_task = asyncio.create_task(scheduler_loop(stop_event))
    try:
        from app.api.platforms import maybe_resume_aimode_backfill

        if maybe_resume_aimode_backfill():
            log_event(
                "INFO",
                "ai_mode_daemon",
                "检测到未完成的冷却回填任务，已自动恢复后台守护进程",
                event_code="daemon_resumed",
            )
    except Exception as exc:
        log_event(
            "WARNING",
            "ai_mode_daemon",
            f"自动恢复回填守护失败: {exc}",
            event_code="daemon_resume_failed",
            event_params={"error": str(exc)},
        )
    log_event(
        "INFO",
        "app",
        f"Gemini 多账号会话同步看板启动，监听 {BIND_HOST}:{BIND_PORT}",
        event_code="app_started",
        event_params={"host": BIND_HOST, "port": BIND_PORT},
    )
    try:
        yield
    finally:
        stop_event.set()
        sched_task.cancel()
        try:
            await sched_task
        except asyncio.CancelledError:
            pass
        log_event("INFO", "app", "Gemini 多账号会话同步看板已关闭", event_code="app_stopped")


app = FastAPI(title="Gemini 多账号会话同步看板", version=__version__, lifespan=lifespan)

PUBLIC_API_PATHS = {
    "/api/health",
    "/api/version",
    "/api/auth/status",
    "/api/auth/setup",
    "/api/auth/login",
    "/api/auth/logout",
}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS and is_auth_enabled():
        if not is_password_configured():
            return JSONResponse(
                status_code=401,
                content={"detail": "尚未设置管理员密码，请先完成首次设置向导", "code": "auth_setup_required"},
            )
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if not verify_session(token):
            return JSONResponse(
                status_code=401,
                content={"detail": "未登录或会话已过期，请先登录", "code": "auth_required"},
            )
    return await call_next(request)


app.include_router(auth.router)
app.include_router(version.router)
app.include_router(backup.router)
app.include_router(takeout.router)
app.include_router(guide.router)
app.include_router(overview.router)
app.include_router(platforms.router)
app.include_router(github_api.router)
app.include_router(webdav_api.router)
app.include_router(webdav_server.router)
app.include_router(web_fetch_api.router)
app.include_router(files_api.router)
app.include_router(cli_sync.router)
app.include_router(search.router)
app.include_router(retrieval_api.router)
app.include_router(accounts.router)
app.include_router(sync.router)
app.include_router(conversations.router)
app.include_router(trash.router)
app.include_router(storage.router)
app.include_router(notify_api.router)
app.include_router(logs.router)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return {"message": "Gemini Sync Dashboard API running"}
    return FileResponse(str(index_file), headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    return {"status": "ok"}


def run() -> None:
    uvicorn.run(
        "app.main:app",
        host=BIND_HOST,
        port=BIND_PORT,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    run()
