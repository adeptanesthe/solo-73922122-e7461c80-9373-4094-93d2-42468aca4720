"""值班会话引擎。

每个值班会话（session_no）绑定一条**长生命周期的 PostgreSQL 连接**：
- 巡检查询走服务端预备语句（psycopg3 prepare_threshold=0，首次执行即 Parse 到服务端）；
- 待核工位、交班单的读写都在该会话自己的连接上完成，连接断开重连后按 session_no 取回，数据不丢；
- 改列后旧的服务端预备语句报 0A000（cached plan must not change result type），
  热修 = 在对应连接上 DEALLOCATE ALL + 清理 psycopg 客户端缓存，下一次执行重新 Parse，
  继续使用服务端预备语句并读到 text 等级；
- 暂停 = 该会话的巡检查询在 API 层直接拒绝（不动连接、不动待核项），在途确认照常。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus

from .config import settings

# 巡检查询：服务端预备语句的载体（改列后结果类型 int -> text，旧计划失效）
INSPECT_SQL = (
    "SELECT station_id, risk_level, note "
    "FROM inspection WHERE station_id = %s"
)
PENDING_INSERT_SQL = (
    "INSERT INTO pending_check (session_no, station_id, item) "
    "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING"
)
PENDING_LIST_SQL = (
    "SELECT station_id, item, created_at FROM pending_check "
    "WHERE session_no = %s ORDER BY id"
)
HANDOVER_INSERT_SQL = (
    "INSERT INTO handover_order (session_no, station_id, item, risk_level) "
    "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING"
)
PENDING_DELETE_SQL = (
    "DELETE FROM pending_check WHERE session_no = %s AND station_id = %s AND item = %s"
)
SESSION_ENSURE_SQL = (
    "INSERT INTO duty_session (session_no, operator) VALUES (%s, %s) ON CONFLICT DO NOTHING"
)


class PausedError(RuntimeError):
    """会话已暂停：巡检查询被 API 拒绝（HTTP 503）。"""


class StalePlanError(RuntimeError):
    """预热的服务端预备语句与改列后的表结构冲突（HTTP 500，0A000）。"""


@dataclass
class SessionConn:
    session_no: int
    operator: str
    conn: psycopg.Connection
    # 可重入锁：confirm 等方法持锁时会复用同一把锁调用内部查询
    lock: threading.RLock = field(default_factory=threading.RLock)
    created_at: float = field(default_factory=time.monotonic)
    paused: bool = False
    # 热修 / 回退时间戳（time.monotonic），用于恢复延迟核对
    fixed_at: float | None = None
    rolled_back_at: float | None = None
    last_error: str | None = None


class DutyEngine:
    def __init__(self, dsn: str, prepare_threshold: int, trace_dir: str | None = None) -> None:
        self._dsn = dsn
        self._prepare_threshold = prepare_threshold
        self._trace_dir = Path(trace_dir) if trace_dir else None
        if self._trace_dir:
            self._trace_dir.mkdir(parents=True, exist_ok=True)
        self._sessions: dict[int, SessionConn] = {}
        self._mu = threading.RLock()
        # 全局回退标记：回退后“只恢复原来的查表行为”——不主动做任何计划维护，
        # 让后续查询回到与热修前一致的路径（遇到旧计划依旧如实报 0A000）。
        self._global_rollback = False

    # ------------------------------------------------------------------ 生命周期
    def init_schema(self, schema_sql: str) -> None:
        with psycopg.connect(self._dsn, autocommit=True) as admin:
            admin.execute(schema_sql)

    def close(self) -> None:
        with self._mu:
            for sc in self._sessions.values():
                try:
                    sc.conn.close()
                except Exception:
                    pass
            self._sessions.clear()

    def _new_conn(self) -> psycopg.Connection:
        conn = psycopg.connect(self._dsn, autocommit=True)
        conn.prepare_threshold = self._prepare_threshold
        if self._trace_dir:
            # libpq 协议级 trace：Parse/Bind/Execute/ErrorResponse 全留痕，
            # 是本环境无 strace 权限时的连接行为对照证据。
            # psycopg3 的 trace 位于底层 PGconn，按 libpq 接口传文件描述符。
            trace_file = (self._trace_dir / f"libpq-{time.time_ns()}.log").open("wb")
            pgconn = conn.pgconn
            pgconn.set_trace_flags(psycopg.pq.Trace.SUPPRESS_TIMESTAMPS)
            pgconn.trace(trace_file.fileno())
            # 文件对象交由连接持有，避免被 GC 关闭导致 fd 失效
            conn._trace_file = trace_file  # type: ignore[attr-defined]
        return conn

    def get_session(self, session_no: int, operator: str = "值班员") -> SessionConn:
        """按编号取会话；连接不在了就重连并重新登记，待核项在表中持久保存。"""
        with self._mu:
            sc = self._sessions.get(session_no)
            if sc is not None and sc.conn.info.transaction_status != TransactionStatus.UNKNOWN:
                return sc
            conn = self._new_conn()
            conn.execute(SESSION_ENSURE_SQL, (session_no, operator))
            if sc is None:
                sc = SessionConn(session_no=session_no, operator=operator, conn=conn)
                self._sessions[session_no] = sc
            else:
                # 断线重连：编号不变、暂停/热修等运行态保留
                sc.conn = conn
            return sc

    def sessions_snapshot(self) -> list[dict]:
        with self._mu:
            out = []
            for no, sc in sorted(self._sessions.items()):
                out.append({
                    "session_no": no,
                    "operator": sc.operator,
                    "paused": sc.paused,
                    "fixed_at_monotonic": sc.fixed_at,
                    "rolled_back_at_monotonic": sc.rolled_back_at,
                    "last_error": sc.last_error,
                    "backend_pid": sc.conn.info.backend_pid,
                    "alive": sc.conn.info.transaction_status != TransactionStatus.UNKNOWN,
                })
            return out

    # ------------------------------------------------------------------ 业务操作
    def warmup(self, session_no: int, operator: str, station_id: int = 10) -> dict:
        """预热会话并确保巡检查询的服务端预备语句可用（幂等，可重复调用）。

        - 预热属于管理动作，不受暂停状态阻挡（不改变暂停标记）；
        - 若连接上残留已失效计划（如表被 DROP 重建、再次改列），先 DEALLOCATE
          再重试一次，使 warmup 本身始终把会话恢复到可查询状态。
        """
        sc = self.get_session(session_no, operator)
        with sc.lock:
            # 幂等重新登记：库被重建等情况下 duty_session 行可能已不在
            sc.conn.execute(SESSION_ENSURE_SQL, (session_no, sc.operator))
            try:
                row = self._query_inspection(sc, station_id)
            except StalePlanError:
                sc.conn.execute("DEALLOCATE ALL")
                row = self._query_inspection(sc, station_id)
                sc.last_error = None
        return row

    def _query_inspection(self, sc: SessionConn, station_id: int) -> dict:
        """执行巡检查询本身（不含暂停判断），并把 0A000 包装为 StalePlanError。"""
        try:
            row = sc.conn.execute(INSPECT_SQL, (station_id,)).fetchone()
        except psycopg.errors.FeatureNotSupported as e:
            # 0A000 cached plan must not change result type
            sc.last_error = f"{e.sqlstate}: {str(e).strip()}"
            # 不做任何自动恢复，原样向上抛 —— 与热修前的原始行为一致
            raise StalePlanError(sc.last_error) from e
        if row is None:
            raise KeyError(f"工位 {station_id} 不存在")
        return {
            "station_id": row[0],
            "risk_level": row[1],
            "risk_python_type": type(row[1]).__name__,
            "note": row[2],
            "backend_pid": sc.conn.info.backend_pid,
        }

    def inspect(self, session_no: int, station_id: int) -> dict:
        sc = self.get_session(session_no)
        with sc.lock:
            if sc.paused:
                raise PausedError(f"会话 {sc.session_no} 已暂停：暂停期间不发起巡检查询")
            return self._query_inspection(sc, station_id)

    def add_pending(self, session_no: int, station_id: int, item: str) -> None:
        sc = self.get_session(session_no)
        with sc.lock:
            sc.conn.execute(SESSION_ENSURE_SQL, (session_no, sc.operator))
            sc.conn.execute(PENDING_INSERT_SQL, (session_no, station_id, item))

    def list_pending(self, session_no: int) -> list[dict]:
        sc = self.get_session(session_no)
        with sc.lock:
            rows = sc.conn.execute(PENDING_LIST_SQL, (session_no,)).fetchall()
        return [
            {"station_id": r[0], "item": r[1], "created_at": r[2].isoformat()}
            for r in rows
        ]

    def list_handover(self, session_no: int | None = None) -> list[dict]:
        # 交班单用独立只读连接查询，任何会话状态（暂停/旧计划）都不影响核对
        with psycopg.connect(self._dsn, autocommit=True) as c:
            if session_no is None:
                rows = c.execute(
                    "SELECT session_no, station_id, item, risk_level, confirmed_at "
                    "FROM handover_order ORDER BY id"
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT session_no, station_id, item, risk_level, confirmed_at "
                    "FROM handover_order WHERE session_no = %s ORDER BY id",
                    (session_no,),
                ).fetchall()
        return [
            {
                "session_no": r[0], "station_id": r[1], "item": r[2],
                "risk_level": r[3], "confirmed_at": r[4].isoformat(),
            }
            for r in rows
        ]

    def confirm(self, session_no: int, station_id: int, item: str) -> dict:
        """在途确认：本会话待核项写入正式交班单并清空，整单只记一次。

        单事务完成 INSERT ... ON CONFLICT DO NOTHING + DELETE；
        唯一约束 (session_no, station_id, item) 保证重复确认不会产生第二条记录。
        与暂停/旧计划状态无关——确认不走巡检查询。
        """
        sc = self.get_session(session_no)
        with sc.lock:
            sc.conn.execute(SESSION_ENSURE_SQL, (session_no, sc.operator))
            # 确认时该工位的当前风险等级可缺（独立连接查，失败不阻断确认）
            risk = None
            try:
                with psycopg.connect(self._dsn, autocommit=True) as c:
                    r = c.execute(
                        "SELECT risk_level FROM inspection WHERE station_id = %s",
                        (station_id,),
                    ).fetchone()
                    risk = r[0] if r else None
            except Exception:
                risk = None
            conn = sc.conn
            if conn.info.transaction_status == TransactionStatus.INTRANS:
                conn.rollback()
            with conn.transaction():
                cur = conn.execute(
                    HANDOVER_INSERT_SQL, (session_no, station_id, item, risk)
                )
                inserted = cur.rowcount
                conn.execute(PENDING_DELETE_SQL, (session_no, station_id, item))
            return {
                "session_no": session_no,
                "station_id": station_id,
                "item": item,
                "risk_level": risk,
                "inserted": inserted,  # 0 = 交班单里已存在，本次只清空待核（整单只记一次）
                "pending_left": len(self.list_pending(session_no)),
            }

    # ------------------------------------------------------------------ 演练管控
    def pause(self, session_no: int) -> None:
        sc = self.get_session(session_no)
        with sc.lock:
            sc.paused = True

    def resume(self, session_no: int) -> None:
        sc = self.get_session(session_no)
        with sc.lock:
            sc.paused = False

    def hotfix(self, session_no: int | None = None) -> dict:
        """热修：在预热连接上 DEALLOCATE ALL，清掉失效的服务端预备语句。

        - 连接保持不变（backend_pid 不变，会话编号/待核项不受影响）；
        - psycopg 客户端缓存通过其公开行为一并清空（DEALLOCATE ALL 命中
          PrepareManager 的 discard 规则），下次执行重新 Parse 出新计划，
          之后依旧走服务端预备语句，但结果列已是 text。
        """
        targets = self._targets(session_no)
        changed = []
        for sc in targets:
            with sc.lock:
                # 显式 DEALLOCATE ALL：服务端计划清空；psycopg 收到该命令状态后
                # 自动丢弃 PrepareManager 的 _names/_counts 缓存（已实测验证），
                # 下一次执行会重新 Parse 出新的服务端预备语句。
                sc.conn.execute("DEALLOCATE ALL")
                sc.fixed_at = time.monotonic()
                sc.last_error = None
                changed.append({
                    "session_no": sc.session_no,
                    "backend_pid": sc.conn.info.backend_pid,
                    "fixed_at_monotonic": sc.fixed_at,
                })
        return {"hotfixed": changed, "global_rollback": self._global_rollback}

    def rollback(self, session_no: int | None = None) -> dict:
        """回退：只恢复原来的查表行为，不触碰交班结果与剩余待核项。

        语义：
        - 数据面（handover_order / pending_check / duty_session）一行不动，
          回退后交班单和剩余待核项照旧可查；
        - 撤销热修标记，之后不再做任何“自动计划维护”，巡检查询回到热修前的
          原始代码路径：若连接上再次出现失效的旧计划（如 DBA 把列改回整数后
          又改文字），API 会如实抛出 0A000，而不是偷偷修复——与热修前行为一致；
        - 已 DEALLOCATE 的计划不会被这个调用重新制造（热修是不可逆的计划缓存
          动作，恢复旧计划靠 DBA 侧 DDL/新会话，见 tests/test_scenarios.py 用例 7）。
        """
        targets = self._targets(session_no)
        changed = []
        for sc in targets:
            with sc.lock:
                sc.rolled_back_at = time.monotonic()
                # 撤销热修时间戳：会话快照不再显示“已热修”
                sc.fixed_at = None
                changed.append({
                    "session_no": sc.session_no,
                    "backend_pid": sc.conn.info.backend_pid,
                    "rolled_back_at_monotonic": sc.rolled_back_at,
                })
        if session_no is None:
            self._global_rollback = True
        return {"rolled_back": changed, "global_rollback": self._global_rollback}

    def _targets(self, session_no: int | None) -> list[SessionConn]:
        with self._mu:
            if session_no is None:
                return list(self._sessions.values())
            return [self.get_session(session_no)]

    def prepared_count(self, session_no: int) -> int:
        sc = self.get_session(session_no)
        with sc.lock:
            return sc.conn.execute("SELECT count(*) FROM pg_prepared_statements").fetchone()[0]


_engine: DutyEngine | None = None


def get_engine() -> DutyEngine:
    global _engine
    if _engine is None:
        _engine = DutyEngine(
            dsn=settings.dsn,
            prepare_threshold=settings.prepare_threshold,
            trace_dir=settings.trace_dir,
        )
    return _engine
