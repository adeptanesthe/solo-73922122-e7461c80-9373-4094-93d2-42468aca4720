#!/usr/bin/env bash
# 一键自检：先跑 pytest 关键场景，再对运行中的 API 跑端到端演示。
# 用法: scripts/verify.sh [API_BASE_URL]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export PG_DSN="${PG_DSN:-host=127.0.0.1 port=55432 user=postgres dbname=postgres}"
export PREPARE_THRESHOLD="${PREPARE_THRESHOLD:-0}"
export SCHEMA_PATH="${SCHEMA_PATH:-$ROOT/app/schema.sql}"

echo "===== pytest 关键场景 ====="
.venv/bin/python -I -m pytest tests/ -v

BASE="${1:-http://127.0.0.1:8000}"
echo "===== 端到端演示 against $BASE ====="
.venv/bin/python -I demo/demo.py "$BASE"
