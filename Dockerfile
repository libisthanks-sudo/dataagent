# ---------- 前端构建 ----------
FROM node:20-alpine AS frontend-build

WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ---------- 后端运行时 ----------
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATAAGENT_ENV=prod \
    DATAAGENT_DATABASE_URL=sqlite:////data/dataagent.db \
    DATAAGENT_STORAGE_DIR=/data/storage \
    DATAAGENT_FRONTEND_DIST=/app/static \
    DATAAGENT_AUTO_CREATE_TABLES=false \
    DATAAGENT_COOKIE_SECURE=false

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/*

COPY backend/pyproject.toml backend/
COPY backend/app backend/app
COPY backend/migrations backend/migrations
COPY backend/alembic.ini backend/alembic.ini
RUN pip install ./backend

COPY --from=frontend-build /app/frontend/dist /app/static
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh

WORKDIR /app/backend
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
    CMD curl -fsS http://127.0.0.1:8000/healthz || exit 1

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
