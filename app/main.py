"""FastAPI 应用入口"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api import accounts, conversations, logs, notify_api, overview, storage, sync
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
    log_event("INFO", "app", f"Gemini 多账号会话同步看板启动，监听 {BIND_HOST}:{BIND_PORT}")
    try:
        yield
    finally:
        stop_event.set()
        sched_task.cancel()
        try:
            await sched_task
        except asyncio.CancelledError:
            pass
        log_event("INFO", "app", "Gemini 多账号会话同步看板已关闭")


app = FastAPI(title="Gemini 多账号会话同步看板", version="0.1.0", lifespan=lifespan)

app.include_router(overview.router)
app.include_router(accounts.router)
app.include_router(sync.router)
app.include_router(conversations.router)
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
    return FileResponse(str(index_file))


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
