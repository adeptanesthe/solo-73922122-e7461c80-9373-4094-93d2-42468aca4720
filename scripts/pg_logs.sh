#!/usr/bin/env bash
# 在 Docker Compose 环境中对照 PostgreSQL 日志里的报错与执行记录。
# 用法: scripts/pg_logs.sh [grep 模式]
set -euo pipefail
PATTERN="${1:-cached plan must not change result type|ERROR|DEALLOCATE|execute _pg3|ALTER TABLE}"
docker compose logs db | grep -E "$PATTERN" || true
