#!/usr/bin/env bash
# 可直接复制执行的 curl 演示（API 已启动时）。
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8000}"
j() { python3 -m json.tool; }

echo "== 预热两条会话（长连接 + 服务端预备语句） =="
# 注意：URL 里的中文需百分号编码（张工/李工），裸中文会被服务器拒绝
curl -sS -X POST "$BASE/sessions/1/warmup?operator=%E5%BC%A0%E5%B7%A5" | j
curl -sS -X POST "$BASE/sessions/2/warmup?operator=%E6%9D%8E%E5%B7%A5" | j

echo "== 各自暂存待核工位 =="
curl -sS -X POST "$BASE/sessions/1/pending" -H 'Content-Type: application/json' \
    -d '{"station_id":10,"item":"核对 A1 UPS 温度"}' | j
curl -sS -X POST "$BASE/sessions/2/pending" -H 'Content-Type: application/json' \
    -d '{"station_id":20,"item":"核对 B1 液位计"}' | j

echo "== 改列：risk_level int -> text =="
curl -sS -X POST "$BASE/admin/alter-column" -H 'Content-Type: application/json' -d '{}' | j

echo "== 暂停会话 2 的查询（暂停确认样例） =="
curl -sS -X POST "$BASE/admin/pause/2" | j
curl -sS "$BASE/sessions/2/inspect?station_id=20" | j   # 503 暂停
curl -sS "$BASE/sessions/1/inspect?station_id=10" | j   # 500 0A000

echo "== 热修（原 API 进程内完成，连接不断） =="
curl -sS -X POST "$BASE/admin/hotfix" | j
curl -sS "$BASE/sessions/1/inspect?station_id=10" | j   # 200，risk_level 为文字

echo "== 在途确认：入交班单并清空；再确认一次验证整单只记一次 =="
curl -sS -X POST "$BASE/sessions/1/confirm" -H 'Content-Type: application/json' \
    -d '{"station_id":10,"item":"核对 A1 UPS 温度"}' | j
curl -sS -X POST "$BASE/sessions/1/confirm" -H 'Content-Type: application/json' \
    -d '{"station_id":10,"item":"核对 A1 UPS 温度"}' | j
curl -sS "$BASE/handover" | j

echo "== 回退：只恢复查表行为，数据照旧 =="
curl -sS -X POST "$BASE/admin/rollback" | j
curl -sS "$BASE/handover" | j
curl -sS "$BASE/sessions/1/pending" | j
