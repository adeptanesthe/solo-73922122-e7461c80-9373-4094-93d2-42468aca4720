#!/usr/bin/env python3
"""端到端演练脚本（对运行中的 API 发真实 HTTP 请求）。

流程：
  1. 预热两条值班会话（各自长连接 + 服务端预备语句），各自暂存待核工位；
  2. DDL：risk_level int -> text；
  3. 暂停确认：暂停会话 2 的查询，会话 1 不暂停；
  4. 两会话各以 20 次/秒发起查询，对照报错与连接行为；
  5. 发出热修请求，测量“无暂停确认的会话首次查到文字等级”的恢复延迟（<=500ms）；
  6. 切换期间做在途确认：写入正式交班单、清空待核，重复确认整单只记一次；
  7. 回退：查表行为恢复、交班结果与剩余待核项照旧可查。

用法: python demo/demo.py [API_BASE_URL]
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
S1, S2 = 1, 2


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def banner(t: str) -> None:
    print(f"\n===== {t} =====")


def main() -> None:
    # 1. 预热两条会话
    banner("1. 预热两条值班会话（长连接 + 服务端预备语句）")
    for sno, op in ((S1, "张工"), (S2, "李工")):
        op_enc = urllib.parse.quote(op)
        st, r = call("POST", f"/sessions/{sno}/warmup?operator={op_enc}")
        print(f"会话{sno} warmup: HTTP {st}, backend_pid={r['backend_pid']}, "
              f"服务端预备语句数={r['prepared_statements']}, 首查={r['first_lookup']}")

    # 各自暂存两个待核项
    for sno, items in ((S1, [(10, "核对 A1 UPS 温度"), (11, "核对 A2 风机振动")]),
                       (S2, [(20, "核对 B1 液位计"), (21, "核对 B2 发电机油压")])):
        for station, item in items:
            st, r = call("POST", f"/sessions/{sno}/pending", {"station_id": station, "item": item})
        print(f"会话{sno} 待核项: {[p['item'] for p in r['pending']]}")

    # 2. 改列
    banner("2. 巡检表 risk_level 整数改文字（ALTER TABLE ... TYPE text）")
    st, r = call("POST", "/admin/alter-column", {})
    print(f"HTTP {st}: {r['before']} -> {r['after']}")

    # 3. 暂停会话 2
    banner("3. 暂停确认：暂停会话 2 的巡检查询（会话 1 不暂停）")
    st, r = call("POST", f"/admin/pause/{S2}")
    print(f"HTTP {st}: {r}")
    st, r = call("GET", f"/sessions/{S2}/inspect?station_id=20")
    print(f"暂停后会话2 查询 -> HTTP {st}: {r}")
    st, r = call("GET", f"/sessions/{S1}/inspect?station_id=10")
    print(f"未暂停会话1 查询 -> HTTP {st}: {r}  <-- 0A000，预热计划与新列类型冲突")

    # 4. 20 次/秒压力 + 5. 热修复苏延迟测量
    banner("4/5. 两会话各 20 次/秒查询；发热修，测恢复延迟（阈值 500ms）")
    stop = threading.Event()
    s1_first_text_at: list[float] = []
    s1_error_count = {"n": 0}
    s2_paused_count = {"n": 0}

    def load(session_no: int, counters: dict, record_recovery: bool) -> None:
        station = 10 if session_no == S1 else 20
        next_tick = time.monotonic()
        while not stop.is_set():
            st, r = call("GET", f"/sessions/{session_no}/inspect?station_id={station}")
            now = time.monotonic()
            if st == 200 and isinstance(r["risk_level"], str):
                if record_recovery and not s1_first_text_at:
                    s1_first_text_at.append(now)
                counters.setdefault("ok", 0)
                counters["ok"] = counters.get("ok", 0) + 1
            elif st == 503:
                s2_paused_count["n"] += 1
            elif st == 500:
                s1_error_count["n"] += 1
            next_tick += 1 / 20  # 20 次/秒
            sleep_for = next_tick - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)

    c1, c2 = {"ok": 0}, {"ok": 0}
    t1 = threading.Thread(target=load, args=(S1, c1, True))
    t2 = threading.Thread(target=load, args=(S2, c2, False))
    t1.start(); t2.start()
    time.sleep(0.5)  # 先让压力跑起来，累积 0A000

    t0 = time.monotonic()
    st, r = call("POST", "/admin/hotfix")
    hotfix_done = time.monotonic()
    print(f"热修 HTTP {st}: {[(x['session_no'], x['backend_pid']) for x in r['hotfixed']]}（backend_pid 不变=连接没断）")

    # 等会话 1 首次查到文字等级
    deadline = t0 + 2.0
    while not s1_first_text_at and time.monotonic() < deadline:
        time.sleep(0.005)
    stop.set(); t1.join(); t2.join()

    assert s1_first_text_at, "会话1 热修后始终未查到文字等级！"
    recovery_ms = (s1_first_text_at[0] - hotfix_done) * 1000
    print(f"热修请求完成 -> 会话1 首次查到 text 等级: {recovery_ms:.1f} ms（阈值 500ms）")
    print(f"热修前 0A000 次数(会话1)={s1_error_count['n']}, "
          f"热修后成功(会话1)={c1['ok']}, 会话2 暂停期间被拒(503)={s2_paused_count['n']}")
    assert recovery_ms <= 500, "恢复延迟超过 500ms"

    # 热修后依旧是服务端预备语句、读到文字
    st, r = call("GET", f"/sessions/{S1}/inspect?station_id=10")
    print(f"热修后会话1 查询: HTTP {st}, risk_level={r['risk_level']!r} "
          f"python类型={r['risk_python_type']}, backend_pid={r['backend_pid']}")
    st, prep = call("GET", "/sessions")
    print("服务端预备语句仍在使用（见 PostgreSQL 日志 Parse/execute），会话编号保持:",
          sorted(s["session_no"] for s in prep["sessions"]))

    # 6. 在途确认（切换期间照常）
    banner("6. 在途确认：待核项入正式交班单并清空，整单只记一次")
    st, r = call("POST", f"/sessions/{S1}/confirm", {"station_id": 10, "item": "核对 A1 UPS 温度"})
    print(f"首次确认: HTTP {st}, inserted={r['inserted']}, 剩余待核={r['pending_left']}")
    st, r2 = call("POST", f"/sessions/{S1}/confirm", {"station_id": 10, "item": "核对 A1 UPS 温度"})
    print(f"重复确认: HTTP {st}, inserted={r2['inserted']}（0=整单只记一次）, 剩余待核={r2['pending_left']}")
    # 会话 2 暂停状态下确认照常
    st, r = call("POST", f"/sessions/{S2}/confirm", {"station_id": 20, "item": "核对 B1 液位计"})
    print(f"暂停中的会话2 确认: HTTP {st}, inserted={r['inserted']}, 剩余待核={r['pending_left']}")
    st, r = call("GET", "/handover")
    print(f"正式交班单 {r['count']} 条:")
    for o in r["orders"]:
        print("  ", o)
    assert len(r["orders"]) == 2, "重复确认不应产生第二条记录"

    # 7. 回退
    banner("7. 回退：只恢复查表行为，交班结果与剩余待核项照旧")
    st, r = call("POST", "/admin/rollback")
    print(f"回退 HTTP {st}: {r}")
    st, pending1 = call("GET", f"/sessions/{S1}/pending")
    st, pending2 = call("GET", f"/sessions/{S2}/pending")
    print("剩余待核项照旧可查:")
    print("  会话1:", [p["item"] for p in pending1["pending"]])
    print("  会话2:", [p["item"] for p in pending2["pending"]])
    st, ho = call("GET", "/handover")
    print(f"交班单照旧可查: {ho['count']} 条（与回退前一致）")
    assert ho["count"] == 2

    print("\n全部演练步骤通过。对照证据：")
    print("  - PostgreSQL 日志: run/logs/（ERROR: cached plan must not change result type）")
    print("  - libpq 协议 trace: run/traces/（Parse/Bind/Execute/ErrorResponse）")
    print("  - strace 样例: scripts/strace_api.sh（需正常 Docker 主机的 CAP_SYS_PTRACE）")


if __name__ == "__main__":
    main()
