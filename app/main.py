"""机房维保值班演练 —— FastAPI 入口。

端点总览：
  GET  /health
  POST /sessions/{session_no}/warmup            预热一条值班会话并生成服务端预备语句
  GET  /sessions                                 会话编号 / 暂停 / 热修状态
  GET  /sessions/{session_no}/inspect?station_id=..   巡检查询（服务端预备语句）
  POST /sessions/{session_no}/pending            暂存待核工位
  GET  /sessions/{session_no}/pending            查看本会话待核项
  POST /sessions/{session_no}/confirm            在途确认：入正式交班单并清空待核
  GET  /handover                                 查正式交班单（回退后照旧可查）
  POST /admin/pause/{session_no}                 暂停确认样例：暂停某会话查询
  POST /admin/resume/{session_no}
  POST /admin/hotfix                             热修（?session_no= 可选，默认全部会话）
  POST /admin/rollback                           回退（只恢复查表行为，数据不动）
  POST /admin/alter-column                       演练用：risk_level 整数改文字
"""
from __future__ import annotations

from pathlib import Path

import psycopg
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from .config import settings
from .db import PausedError, StalePlanError, get_engine

app = FastAPI(title="机房维保值班热修演练", version="1.0")


class PendingIn(BaseModel):
    station_id: int
    item: str = Field(..., min_length=1)


class ConfirmIn(BaseModel):
    station_id: int
    item: str = Field(..., min_length=1)


class AlterColumnIn(BaseModel):
    # 演示用：允许指定转换表达式，默认按整数转字符串
    using: str = "risk_level::text"

    @field_validator("using")
    @classmethod
    def _guard_using(cls, v: str) -> str:
        # 演练端点的最小防护：只允许单表达式，拒绝语句分隔/注释，必须引用目标列
        if ";" in v or "--" in v or "/*" in v or "risk_level" not in v:
            raise ValueError("using 只能是引用 risk_level 的单个转换表达式")
        return v


@app.on_event("startup")
def _startup() -> None:
    engine = get_engine()
    engine.init_schema(Path(settings.schema_path).read_text(encoding="utf-8"))


@app.on_event("shutdown")
def _shutdown() -> None:
    get_engine().close()


@app.get("/health")
def health() -> dict:
    engine = get_engine()
    return {"status": "ok", "sessions": [s["session_no"] for s in engine.sessions_snapshot()]}


@app.post("/sessions/{session_no}/warmup")
def warmup(session_no: int, operator: str = Query("值班员")) -> dict:
    """预热：建立该会话的长连接，并执行一次巡检查询以生成服务端预备语句。

    幂等：重复调用时若连接上有失效计划会自动清理后重建，不会让预热本身失败。
    """
    engine = get_engine()
    sc = engine.get_session(session_no, operator)
    row = engine.warmup(session_no, operator)
    return {
        "session_no": session_no,
        "backend_pid": sc.conn.info.backend_pid,
        "prepared_statements": engine.prepared_count(session_no),
        "first_lookup": row,
    }


@app.get("/sessions")
def sessions() -> dict:
    return {"sessions": get_engine().sessions_snapshot()}


@app.get("/sessions/{session_no}/inspect")
def inspect(session_no: int, station_id: int) -> dict:
    engine = get_engine()
    try:
        return engine.inspect(session_no, station_id)
    except PausedError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except StalePlanError as e:
        # 0A000 cached plan must not change result type —— 热修前的原始报错
        raise HTTPException(status_code=500, detail=str(e)) from e
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.post("/sessions/{session_no}/pending", status_code=201)
def add_pending(session_no: int, body: PendingIn) -> dict:
    engine = get_engine()
    engine.get_session(session_no)  # 确保会话已登记
    engine.add_pending(session_no, body.station_id, body.item)
    return {"session_no": session_no, "pending": engine.list_pending(session_no)}


@app.get("/sessions/{session_no}/pending")
def list_pending(session_no: int) -> dict:
    return {"session_no": session_no, "pending": get_engine().list_pending(session_no)}


@app.post("/sessions/{session_no}/confirm")
def confirm(session_no: int, body: ConfirmIn) -> dict:
    try:
        return get_engine().confirm(session_no, body.station_id, body.item)
    except Exception as e:  # 待核项不存在等
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/handover")
def handover(session_no: int | None = None) -> dict:
    rows = get_engine().list_handover(session_no)
    return {"count": len(rows), "orders": rows}


@app.post("/admin/pause/{session_no}")
def pause(session_no: int) -> dict:
    get_engine().pause(session_no)
    return {"session_no": session_no, "paused": True}


@app.post("/admin/resume/{session_no}")
def resume(session_no: int) -> dict:
    get_engine().resume(session_no)
    return {"session_no": session_no, "paused": False}


@app.post("/admin/hotfix")
def hotfix(session_no: int | None = Query(None)) -> dict:
    return get_engine().hotfix(session_no)


@app.post("/admin/rollback")
def rollback(session_no: int | None = Query(None)) -> dict:
    return get_engine().rollback(session_no)


@app.post("/admin/alter-column")
def alter_column(body: AlterColumnIn) -> dict:
    """演练用 DDL：巡检表风险等级 int -> text（用独立管理连接执行）。"""
    engine = get_engine()
    with psycopg.connect(settings.dsn, autocommit=True) as admin:
        before = admin.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name='inspection' AND column_name='risk_level'"
        ).fetchone()[0]
        admin.execute(
            f"ALTER TABLE inspection ALTER COLUMN risk_level TYPE text USING {body.using}"
        )
        after = admin.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name='inspection' AND column_name='risk_level'"
        ).fetchone()[0]
    return {"before": before, "after": after, "sessions": engine.sessions_snapshot()}
