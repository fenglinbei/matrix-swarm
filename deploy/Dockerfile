# syntax=docker/dockerfile:1.7
# =============================================================================
# Matrix Swarm Multi-Stage Production Dockerfile
# Stage 1: Build pure 3-tab React + Vite Web Cockpit
# Stage 2: Minimal Python 3.12 runtime serving FastAPI Hub + bundled Web UI
# =============================================================================

FROM node:22-alpine AS web-builder
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MATRIX_DATA_DIR=/data \
    MATRIX_AUTH_MODE=token

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 matrix \
    && useradd --uid 10001 --gid 10001 --create-home --shell /bin/bash matrix \
    && mkdir -p /data \
    && chown -R matrix:matrix /data /app

COPY pyproject.toml README.md LICENSE NOTICE ./
COPY matrix_swarm/ ./matrix_swarm/
COPY --from=web-builder /build/web/dist ./matrix_swarm/_web_dist

RUN pip install --no-cache-dir . \
    && chown -R matrix:matrix /app

USER matrix
VOLUME ["/data"]
EXPOSE 18770

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:18770/healthz || exit 1

CMD ["uvicorn", "matrix_swarm.hub.main:app", "--host", "0.0.0.0", "--port", "18770"]
