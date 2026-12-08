#!/usr/bin/env bash
# 无 Docker 环境下的本地演练启动器（本机已验证）：
# 用 pgserver 内置的 PostgreSQL 16 二进制起库，再用 venv 起 API。
# 用法: scripts/local_run.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PGBIN="$ROOT/.venv/lib/python3.11/site-packages/pgserver/pginstall/bin"
PGDATA="$ROOT/run/pgdata"
LOGDIR="$ROOT/run/logs"
mkdir -p "$LOGDIR"

if [ ! -d "$PGDATA" ]; then
    "$PGBIN/initdb" -D "$PGDATA" -U postgres --auth=trust --encoding=utf8 >/dev/null
    cat >> "$PGDATA/postgresql.conf" <<EOF
listen_addresses = '127.0.0.1'
port = 55432
unix_socket_directories = '/tmp'
logging_collector = on
log_directory = '$LOGDIR'
log_filename = 'postgresql-%H%M%S.log'
log_line_prefix = '%m [%p] %a %u@%d '
log_statement = 'all'
log_min_messages = info
log_min_error_statement = error
EOF
fi

"$PGBIN/pg_ctl" -D "$PGDATA" -w -l "$LOGDIR/startup.log" start
"$PGBIN/pg_isready" -h 127.0.0.1 -p 55432

export PG_DSN="host=127.0.0.1 port=55432 user=postgres dbname=postgres"
export PREPARE_THRESHOLD=0
export PG_TRACE_DIR="$ROOT/run/traces"
export SCHEMA_PATH="$ROOT/app/schema.sql"
exec "$ROOT/.venv/bin/uvicorn" app.main:app --host 127.0.0.1 --port 8000
