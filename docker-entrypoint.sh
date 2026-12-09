#!/bin/sh
# 容器入口：确保数据目录存在 → 数据库迁移 → 启动服务
set -eu

mkdir -p /data/storage

echo "[dataagent] running database migrations..."
alembic upgrade head

echo "[dataagent] starting: $*"
exec "$@"
