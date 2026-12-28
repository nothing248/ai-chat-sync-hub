FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    GSD_HOST=0.0.0.0 \
    GSD_PORT=8787 \
    GSD_DATA_DIR=/app/data \
    GSD_STORAGE_ROOT=/app/data/exports

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY app ./app
COPY static ./static

RUN uv sync --frozen --no-dev

VOLUME ["/app/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -sf http://127.0.0.1:${GSD_PORT}/api/health || exit 1

CMD ["uv", "run", "--no-sync", "gemini-sync-dashboard"]
