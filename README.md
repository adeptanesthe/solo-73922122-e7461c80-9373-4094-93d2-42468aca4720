# 机房维保值班热修演练（FastAPI + PostgreSQL）

## 背景与核心机制

机房维保值班员把**待核工位暂存在各自的 PostgreSQL 会话**里（本项目即每个值班编号
绑定一条长生命周期连接）。巡检表 `inspection.risk_level` 从整数改为文字后，已预热
（已生成**服务端预备语句**）的查询开始报错。

报错根因（已在 PostgreSQL 16.2 上实测确认）：

1. 预热会话通过 libpq 扩展协议 `Parse` 把查询注册为服务端预备语句，结果列类型
   在计划缓存里固定为 `int4`（OID 23）；
2. 另一条连接执行 `ALTER TABLE ... ALTER COLUMN risk_level TYPE text`，
   **不会通知**任何已预热会话；
3. 预热会话继续 `Bind/Execute` 旧计划，PostgreSQL 计划缓存校验发现结果类型变为
   `text`（OID 25），抛出：
   `ERROR 0A000: cached plan must not change result type`（`plancache.c RevalidateCachedQuery`）；
4. psycopg3 **不会自愈**（实测连续重试仍报同一错误），必须显式
   `DEALLOCATE ALL`：服务端计划清空，同时 psycopg 的 `PrepareManager`
   自动丢弃客户端缓存；下次执行重新 `Parse`，之后依旧走服务端预备语句，但读到文字等级。

**热修** = 在原 API 进程内、对对应连接执行 `DEALLOCATE ALL`（连接不断、会话编号与
待核项不动）。**回退** = 撤销热修状态、恢复热修前的原始查表行为，数据面一行不动。

## 目录结构

```
app/
  config.py            配置（DSN、prepare_threshold、协议 trace 目录）
  db.py                DutyEngine：会话长连接、预备语句、暂停/热修/回退、待核项、交班单
  main.py              FastAPI 端点
  schema.sql           初始 schema（risk_level 为整数）+ 幂等播种
demo/
  demo.py              端到端演练（含 20 次/秒压力与 500ms 恢复延迟测量）
  curl_demo.sh         可直接复制执行的 curl 演示
scripts/
  local_run.sh         无 Docker 时用 pgserver 内置 PG16 本地启动
  verify.sh            一键自检（pytest + 端到端演示）
  strace_api.sh        strace 对照样例（需正常主机的 CAP_SYS_PTRACE）
  pg_logs.sh           从 Compose 提取 PostgreSQL 关键日志
tests/
  test_scenarios.py    8 个关键场景实测
docker-compose.yml     数据库 + API（标准交付方式）
Dockerfile
```

## 运行方式一：Docker Compose（标准）

```bash
docker compose up --build -d
docker compose ps
# 端到端演示
python3 demo/demo.py            # 或 bash demo/curl_demo.sh
```

- 数据库：`postgres:16-alpine`，已打开 `log_statement=all` 与错误日志；
- API：`PREPARE_THRESHOLD=0`（首次执行即生成服务端预备语句，贴近已预热生产会话），
  `PG_TRACE_DIR` 输出 libpq 协议 trace 到 `./run/traces`。

## 运行方式二：本机无 Docker（本仓库实测使用的方式）

沙箱内若没有 Docker，可用 PyPI 上的 `pgserver`（内置 PostgreSQL 16 二进制）：

```bash
python3 -m venv .venv || true          # 若无 ensurepip 见下方“环境备注”
.venv/bin/pip install -r requirements-dev.txt pgserver
bash scripts/local_run.sh              # 另开终端：
.venv/bin/python demo/demo.py
```

## API 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/sessions/{no}/warmup?operator=` | 预热会话（幂等）：建长连接并生成服务端预备语句 |
| GET  | `/sessions` | 会话编号 / 暂停 / 热修 / 回退状态、backend_pid |
| GET  | `/sessions/{no}/inspect?station_id=` | 巡检查询（服务端预备语句；暂停→503，旧计划→500/0A000） |
| POST | `/sessions/{no}/pending` | 暂存待核工位 `{station_id,item}` |
| GET  | `/sessions/{no}/pending` | 本会话待核项 |
| POST | `/sessions/{no}/confirm` | 在途确认：入正式交班单并清空待核（事务+唯一约束，整单只记一次） |
| GET  | `/handover?session_no=` | 正式交班单（独立只读连接，任何会话状态都可查） |
| POST | `/admin/pause/{no}` / `/admin/resume/{no}` | 暂停 / 恢复确认样例 |
| POST | `/admin/hotfix?session_no=` | 热修：对连接 `DEALLOCATE ALL`（缺省全部会话） |
| POST | `/admin/rollback?session_no=` | 回退：只恢复查表行为，数据不动 |
| POST | `/admin/alter-column` | 演练 DDL：risk_level int → text |

## 关键语义（与需求逐条对应）

- **服务端预备语句**：`prepare_threshold=0`，协议 trace 可见 `Parse "_pg3_N"`；
  热修后重新 `Parse` 出新计划，仍为服务端预备语句。
- **会话编号与待核项保得住**：编号是应用层键，待核项落在 `pending_check` 表；
  热修不断连接（`backend_pid` 不变），断线重连后按编号取回（见测试 8）。
- **在途确认**：单事务 `INSERT ... ON CONFLICT DO NOTHING` + `DELETE`，
  唯一约束 `(session_no,station_id,item)` 保证整单只记一次；确认不走巡检查询，
  暂停/旧计划状态下照常（见测试 3、6）。
- **回退**：只撤销热修标记、恢复热修前查表路径（再次出现旧计划时如实报 0A000），
  `handover_order` / `pending_check` 一行不动（见测试 7）。
- **恢复延迟 ≤500ms**：两会话各 20 次/秒查询，从热修请求发出到未暂停会话首次
  查到文字等级，实测 **≈48–51ms**（见测试 5 与演示输出）。

## 日志与 strace 对照

| 证据源 | 位置 | 能看到什么 |
|---|---|---|
| PostgreSQL 日志 | Compose: `docker compose logs db`；本地: `run/logs/` | `ERROR: cached plan must not change result type`、`execute _pg3_N`、`DEALLOCATE ALL`、`ALTER TABLE` |
| libpq 协议 trace | `run/traces/libpq-*.log`（`PG_TRACE_DIR`） | `Parse/Bind/Execute/ErrorResponse` 报文，含 RowDescription 类型 OID 23→25 |
| strace | `scripts/strace_api.sh` | API 进程的 `connect/sendto/recvfrom` 连接行为，按时间戳与 PG 日志对照 |

协议 trace 实测片段（热修前后同一条查询）：

```
B  ErrorResponse  C "0A000" M "cached plan must not change result type" R "RevalidateCachedQuery"
F  Parse  "_pg3_5" "DEALLOCATE ALL"
F  Parse  "_pg3_6" "SELECT station_id, risk_level, note FROM inspection WHERE station_id = $1"
B  RowDescription ... "risk_level" ... 25 65535 ...     -- 25=text（热修前为 23=int4）
```

## 实测记录（本环境，PostgreSQL 16.2 + Python 3.11 + psycopg 3.3.10）

- `pytest tests/`：**8/8 通过**；
- `demo/demo.py`：全流程通过，恢复延迟 47.9ms / 48.5ms（阈值 500ms）；
- 热修前未暂停会话 0A000 持续报错（演示中 11 次），暂停会话 503 拒绝 12 次，
  热修后立即恢复 text；
- `demo/curl_demo.sh`：可重复执行（warmup/确认均幂等）。

## 环境备注与剩余事项

1. 本沙箱 seccomp 禁止 `ptrace`（`PTRACE_TRACEME` 返回 EPERM，无 CAP_SYS_PTRACE），
   strace 无法运行；已提供在正常 Docker 主机可直接使用的 `scripts/strace_api.sh`，
   本地用等价的 libpq 协议 trace 完成连接行为对照。
2. 本沙箱无法访问 Docker Hub / GitHub（PyPI 与 Debian 镜像可达），因此 Compose
   配置未经本机 `docker compose up` 实跑，仅在本地用 pgserver 的等价 PostgreSQL 16
   完成全部实测；上正常主机后建议先跑 `scripts/verify.sh`。
3. 若系统 Python 缺 `ensurepip`（Debian slim 常见），可用
   `curl https://bootstrap.pypa.io/get-pip.py -o get-pip.py && python get-pip.py`
   引导 pip 后再建虚拟环境。
4. 生产化剩余项：端点加鉴权、DDL 端点改为审计/灰度流程、连接池与重试策略、
   压测时长拉长后的延迟分位数统计。
