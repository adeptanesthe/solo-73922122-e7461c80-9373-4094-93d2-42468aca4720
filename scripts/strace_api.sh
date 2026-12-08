#!/usr/bin/env bash
# strace 对照样例：在正常 Docker 主机（有 CAP_SYS_PTRACE）上跟踪 API 进程的
# 网络连接行为（connect/sendto/recvfrom 对应 libpq 的 TCP 收发），
# 与 PostgreSQL 容器日志里的 ERROR / execute 记录按时间戳对照。
#
# 用法（Compose 已启动后）:
#   scripts/strace_api.sh            # 跟踪整个 uvicorn 进程树
#   scripts/strace_api.sh <PID>      # 只跟踪指定 PID
#
# 本沙箱 seccomp 禁止 ptrace（PTRACE_TRACEME 返回 EPERM），
# 因此本地实测改用 app 内置的 libpq 协议 trace（PG_TRACE_DIR），产物在 run/traces/。
set -euo pipefail

API_CONTAINER="${API_CONTAINER:-$(docker compose ps -q api)}"
if [ -z "$API_CONTAINER" ]; then
    echo "找不到 api 容器，请先 docker compose up -d" >&2
    exit 1
fi

PID="${1:-$(docker exec "$API_CONTAINER" sh -c 'pgrep -f uvicorn | head -1')}"
OUT="run/strace-$(date +%H%M%S).log"
mkdir -p run

echo "跟踪容器 $API_CONTAINER 内 PID=$PID，输出 $OUT"
# -f 跟踪线程/子进程；-tt 微秒时间戳；-s 256 展开报文前缀；yy 打印 socket 对端
docker exec --cap-add=SYS_PTRACE "$API_CONTAINER" \
    sh -c "command -v strace >/dev/null || (apt-get update && apt-get install -y strace)"
docker exec --cap-add=SYS_PTRACE "$API_CONTAINER" \
    strace -f -tt -s 256 -yy -e trace=network,process -p "$PID" 2>&1 | tee "$OUT"
