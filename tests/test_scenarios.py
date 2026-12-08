"""关键场景实测（对本地 PostgreSQL 16 跑 FastAPI TestClient）。

覆盖：
  1. 预热即生成服务端预备语句；
  2. 改列后预热会话报 0A000（cached plan must not change result type）；
  3. 暂停只挡查询、不挡在途确认；
  4. 热修后读到 text、连接不断、会话编号与待核项保留、仍走服务端预备语句；
  5. 20 次/秒/会话压力下，热修恢复延迟 <= 500ms；
  6. 确认幂等：整单只记一次并清空待核；
  7. 回退后交班结果/待核项照旧，且原始查表行为可重现；
  8. 连接断线重连后会话编号与待核项仍在。
"""
from __future__ import annotations

import threading
import time

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db import get_engine
from app.main import app


@pytest.fixture()
def client():
    # 清库重建，保证每个用例从整数列的初始状态开始
    with psycopg.connect(settings.dsn, autocommit=True) as admin:
        admin.execute(
            "DROP TABLE IF EXISTS handover_order, pending_check, duty_session, inspection CASCADE"
        )
    engine = get_engine()
    engine.close()
    import app.db as dbmod
    dbmod._engine = None  # 强制按新库重建引擎
    with TestClient(app) as c:
        yield c


def _warm(client, sno: int) -> dict:
    r = client.post(f"/sessions/{sno}/warmup?operator=op{sno}")
    assert r.status_code == 200
    return r.json()


def test_01_warmup_creates_server_prepared_statements(client):
    r1 = _warm(client, 1)
    r2 = _warm(client, 2)
    assert r1["prepared_statements"] >= 1
    assert r2["prepared_statements"] >= 1
    assert r1["backend_pid"] != r2["backend_pid"]  # 两条独立后端连接
    # 初始整数等级
    r = client.get("/sessions/1/inspect?station_id=10")
    assert r.status_code == 200
    assert r.json()["risk_python_type"] == "int"


def test_02_alter_column_breaks_warmed_sessions_with_0A000(client):
    _warm(client, 1)
    r = client.post("/admin/alter-column", json={})
    assert r.status_code == 200 and r.json()["after"] == "text"

    r = client.get("/sessions/1/inspect?station_id=10")
    assert r.status_code == 500
    assert "cached plan must not change result type" in r.json()["detail"]
    assert "0A000" in r.json()["detail"]


def test_03_pause_blocks_inspect_but_not_confirm(client):
    _warm(client, 2)
    client.post("/sessions/2/pending", json={"station_id": 20, "item": "核对 B1 液位计"})
    r = client.post("/admin/pause/2")
    assert r.status_code == 200

    r = client.get("/sessions/2/inspect?station_id=20")
    assert r.status_code == 503  # 暂停确认：查询被挡

    # 在途确认照常，且不依赖巡检查询
    r = client.post("/sessions/2/confirm", json={"station_id": 20, "item": "核对 B1 液位计"})
    assert r.status_code == 200 and r.json()["inserted"] == 1
    r = client.get("/sessions/2/pending")
    assert r.json()["pending"] == []  # 待核已清空


def test_04_hotfix_recovers_text_keeps_session_and_pending(client):
    w1 = _warm(client, 1)
    _warm(client, 2)
    client.post("/sessions/1/pending", json={"station_id": 11, "item": "核对 A2 风机振动"})
    client.post("/sessions/2/pending", json={"station_id": 21, "item": "核对 B2 发电机油压"})
    client.post("/admin/alter-column", json={})

    r = client.post("/admin/hotfix")
    assert r.status_code == 200
    fixed_pids = {x["backend_pid"] for x in r.json()["hotfixed"]}

    r = client.get("/sessions/1/inspect?station_id=10")
    assert r.status_code == 200
    body = r.json()
    assert body["risk_python_type"] == "str"          # 读到文字等级
    assert body["backend_pid"] in fixed_pids           # 连接没断
    assert body["backend_pid"] == w1["backend_pid"]    # 同一后端进程

    # 会话编号与各自待核项都保得住
    snap = client.get("/sessions").json()["sessions"]
    assert {s["session_no"] for s in snap} == {1, 2}
    p1 = [p["item"] for p in client.get("/sessions/1/pending").json()["pending"]]
    p2 = [p["item"] for p in client.get("/sessions/2/pending").json()["pending"]]
    assert p1 == ["核对 A2 风机振动"] and p2 == ["核对 B2 发电机油压"]

    # 热修后继续走服务端预备语句（再次执行后 pg_prepared_statements 重新出现）
    client.get("/sessions/1/inspect?station_id=10")
    engine = get_engine()
    assert engine.prepared_count(1) >= 1


def test_05_recovery_latency_under_500ms_at_20qps(client):
    _warm(client, 1)  # 不暂停
    _warm(client, 2)
    client.post("/admin/pause/2")
    client.post("/admin/alter-column", json={})

    engine = get_engine()
    stop = threading.Event()
    first_text_at: list[float] = []
    errors = {"n": 0}

    def load():
        tick = time.monotonic()
        while not stop.is_set():
            try:
                row = engine.inspect(1, 10)
                if isinstance(row["risk_level"], str) and not first_text_at:
                    first_text_at.append(time.monotonic())
            except Exception:
                errors["n"] += 1
            tick += 1 / 20  # 20 次/秒
            delta = tick - time.monotonic()
            if delta > 0:
                time.sleep(delta)

    t = threading.Thread(target=load)
    t.start()
    time.sleep(0.4)  # 累积若干次 0A000

    t_sent = time.monotonic()  # 发出热修请求的时刻
    engine.hotfix()
    deadline = t_sent + 2.0
    while not first_text_at and time.monotonic() < deadline:
        time.sleep(0.002)
    stop.set()
    t.join()

    assert first_text_at, "热修后未恢复"
    latency_ms = (first_text_at[0] - t_sent) * 1000
    assert errors["n"] > 0  # 热修前确实在报 0A000
    assert latency_ms <= 500, f"恢复延迟 {latency_ms:.1f}ms 超过 500ms"
    print(f"\n恢复延迟: {latency_ms:.1f} ms（热修前 0A000 {errors['n']} 次）")


def test_06_confirm_idempotent_single_handover_record(client):
    _warm(client, 1)
    client.post("/sessions/1/pending", json={"station_id": 10, "item": "核对 A1 UPS 温度"})
    payload = {"station_id": 10, "item": "核对 A1 UPS 温度"}

    r1 = client.post("/sessions/1/confirm", json=payload)
    r2 = client.post("/sessions/1/confirm", json=payload)  # 在途重复确认
    assert r1.json()["inserted"] == 1
    assert r2.json()["inserted"] == 0  # 整单只记一次

    orders = client.get("/handover").json()
    assert orders["count"] == 1
    assert client.get("/sessions/1/pending").json()["pending"] == []


def test_07_rollback_preserves_data_and_original_behavior_returns(client):
    _warm(client, 3)
    client.post("/sessions/3/pending", json={"station_id": 10, "item": "待核-X"})
    client.post("/admin/alter-column", json={})
    client.post("/admin/hotfix")
    client.post("/sessions/3/confirm", json={"station_id": 10, "item": "待核-X"})
    # 留一个未确认项，验证回退后剩余待核项可查
    client.post("/sessions/3/pending", json={"station_id": 11, "item": "待核-Y"})

    r = client.post("/admin/rollback")
    assert r.status_code == 200 and r.json()["global_rollback"] is True

    # 数据面一行不动
    assert client.get("/handover").json()["count"] == 1
    left = [p["item"] for p in client.get("/sessions/3/pending").json()["pending"]]
    assert left == ["待核-Y"]

    # DBA 把列恢复为整数后，新会话按“原来的查表行为”工作；再次改列时，
    # 该会话重新表现出热修前的 0A000 —— 证明回退恢复的是原始查表行为而非掩盖错误
    with psycopg.connect(settings.dsn, autocommit=True) as admin:
        admin.execute("ALTER TABLE inspection ALTER COLUMN risk_level TYPE int USING risk_level::int")
    _warm(client, 4)
    r = client.get("/sessions/4/inspect?station_id=10")
    assert r.status_code == 200 and r.json()["risk_python_type"] == "int"
    client.post("/admin/alter-column", json={})
    r = client.get("/sessions/4/inspect?station_id=10")
    assert r.status_code == 500 and "0A000" in r.json()["detail"]


def test_08_pending_survives_connection_reconnect(client):
    _warm(client, 5)
    client.post("/sessions/5/pending", json={"station_id": 20, "item": "断线保护项"})
    engine = get_engine()
    sc = engine.get_session(5)
    old_pid = sc.conn.info.backend_pid
    sc.conn.close()  # 模拟连接断开

    r = client.get("/sessions/5/pending")
    assert r.status_code == 200
    assert [p["item"] for p in r.json()["pending"]] == ["断线保护项"]
    assert engine.get_session(5).conn.info.backend_pid != old_pid  # 已重连，编号不变
