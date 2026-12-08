"""状态存储：SQLite，带 generation CAS 与"当天只发一次"约束。

设计要点：
- 每个 (account_id, target_id, day) 只有一条记录，唯一索引保证幂等。
- claim 用 generation 比较并交换（CAS），避免并发 worker 重复处理同一目标。
- 不确定结果落 needs_verification，当天不再自动重发。
- attempts 受 maxAttemptsPerDay 限制。

并发事实（2026-12-05 压测）：Web 与 cron 是两个进程，都可能在同一秒判定"当天还
没有记录"后同时 INSERT。两个坑：
1. 直接 INSERT 会撞主键抛 IntegrityError → 改用 INSERT OR IGNORE，后到的一方
   静默失败再看现状；
2. SQLite 在 WAL 库刚建、尚未有 -wal 文件时被第二个连接并发写，会抛
   "attempt to write a readonly database"（Windows 实测必现，Linux 上也可能
   表现为 database is locked）。这是瞬时状态，统一用短重试兜住——
   旧实现让异常冒到调度层，整轮任务直接中断。
"""
from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

T = TypeVar("T")

# 可重试的 SQLite 瞬时错误特征
_RETRY_HINTS = ("readonly", "locked", "busy")
_RETRY_TIMES = 4

# in_flight 超过这个时长视为"进程中途死掉"，允许别的进程接管重试。
IN_FLIGHT_TAKEOVER_SECONDS = 30 * 60


class StateStore:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.getenv("SPARKFLOW_STATE_FILE", "data/state.db")
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        # journal_mode 不在这里设：它对库是持久属性，只在 _init 里设一次。
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """确保每次操作后关闭连接；Windows 上未关闭的连接会锁住 db 文件。"""
        conn = self._conn()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _retry(self, fn: Callable[[], T]) -> T:
        """瞬时锁冲突/只读态重试。非瞬时错误（语法、约束）立即抛出。"""
        for attempt in range(_RETRY_TIMES):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if not any(h in msg for h in _RETRY_HINTS) or attempt == _RETRY_TIMES - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))
        raise AssertionError("unreachable")

    def _init(self) -> None:
        # WAL 只在建库时设一次（库级持久属性）。极少数只读介质上会失败，
        # 退化为默认日志模式即可，不该让整个进程起不来。
        try:
            with self._session() as c:
                c.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        with self._session() as c:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS sends (
                    account_id TEXT NOT NULL,
                    target_id  TEXT NOT NULL,
                    day        TEXT NOT NULL,
                    status     TEXT NOT NULL,
                    evidence   TEXT NOT NULL DEFAULT 'none',
                    attempts   INTEGER NOT NULL DEFAULT 0,
                    generation INTEGER NOT NULL DEFAULT 0,
                    detail     TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (account_id, target_id, day)
                )
                """
            )

    def get(self, account_id: str, target_id: str, day: str) -> dict[str, Any] | None:
        def run() -> dict[str, Any] | None:
            with self._session() as c:
                row = c.execute(
                    "SELECT * FROM sends WHERE account_id=? AND target_id=? AND day=?",
                    (account_id, target_id, day),
                ).fetchone()
                return dict(row) if row else None

        return self._retry(run)

    def claim(
        self,
        account_id: str,
        target_id: str,
        day: str,
        max_attempts: int,
        min_retry_seconds: int = 0,
        force: bool = False,
    ) -> bool:
        """原子占位：不存在则插入 in_flight；存在且可重试则 generation+1 占位。

        min_retry_seconds：失败后至少隔这么久才允许再试。定时器每分钟跑一轮，
        旧实现让失败目标在到点后连续三轮一分钟内全部重试完，maxAttemptsPerDay
        形同虚设（三次机会三分钟烧光，后面全天不再尝试）。现在默认拉到
        dispatch.retryGapMinutes（20 分钟），把重试摊开到当天剩余时间里。

        force：手动「立即执行」勾选"忽略时间点（当天已发也会再发一条）"时传 True。
        绕开"当天已发/次数用尽/失败冷却"三道去重，但**不碰 in_flight**——正在
        发送的占位必须等它收尾（或超时接管），否则两个 worker 会同时给同一好友
        发消息。generation CAS 仍保留，并发安全不变（2026-12-08 现场 bug）。
        """

        def run() -> bool:
            with self._session() as c:
                cur = c.execute(
                    """INSERT OR IGNORE INTO sends(account_id,target_id,day,status,attempts,generation)
                       VALUES(?,?,?,'in_flight',1,1)""",
                    (account_id, target_id, day),
                )
                if cur.rowcount == 1:
                    return True
                row = c.execute(
                    """SELECT status, attempts, generation,
                              CAST(strftime('%s','now') - strftime('%s', updated_at) AS INTEGER) AS age
                       FROM sends WHERE account_id=? AND target_id=? AND day=?""",
                    (account_id, target_id, day),
                ).fetchone()
                if row is None:
                    # 并发方在同一事务里插入又回滚：本次按失败处理，下一轮再来
                    return False
                # 正在发送中的占位任何模式都不能抢：俩 worker 同时发给同一好友
                if row["status"] == "in_flight" and int(row["age"] or 0) < IN_FLIGHT_TAKEOVER_SECONDS:
                    return False
                if not force:
                    if row["status"] in ("sent", "needs_verification"):
                        return False
                    if row["attempts"] >= max_attempts:
                        return False
                    age = int(row["age"] or 0)
                    if row["status"] == "failed" and min_retry_seconds > 0:
                        if age < min_retry_seconds:
                            return False
                # in_flight 超过 30 分钟仍未收尾，说明进程在发送途中被杀（容器重启/
                # 断电），没有谁会把这条记录改回来。占着不放会让该目标当天永久跳过，
                # 所以按超时接管重试。
                cur = c.execute(
                    """UPDATE sends SET status='in_flight', attempts=attempts+1,
                       generation=generation+1, updated_at=datetime('now')
                       WHERE account_id=? AND target_id=? AND day=? AND generation=?""",
                    (account_id, target_id, day, row["generation"]),
                )
                return cur.rowcount == 1

        return self._retry(run)

    def finish(
        self,
        account_id: str,
        target_id: str,
        day: str,
        generation: int,
        status: str,
        evidence: str,
        detail: str = "",
    ) -> bool:
        """CAS 提交：generation 不匹配说明已被其他 worker 接管，放弃写入。"""

        def run() -> bool:
            with self._session() as c:
                cur = c.execute(
                    """UPDATE sends SET status=?, evidence=?, detail=?, updated_at=datetime('now')
                       WHERE account_id=? AND target_id=? AND day=? AND generation=? AND status='in_flight'""",
                    (status, evidence, detail[:500], account_id, target_id, day, generation),
                )
                return cur.rowcount == 1

        return self._retry(run)

    def release(self, account_id: str, target_id: str, day: str, generation: int) -> None:
        """worker 异常时回退 in_flight，允许后续重试。"""

        def run() -> None:
            with self._session() as c:
                c.execute(
                    """UPDATE sends SET status='failed', updated_at=datetime('now')
                       WHERE account_id=? AND target_id=? AND day=? AND generation=? AND status='in_flight'""",
                    (account_id, target_id, day, generation),
                )

        self._retry(run)

    def history(self, day: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        def run() -> list[dict[str, Any]]:
            with self._session() as c:
                if day:
                    rows = c.execute(
                        "SELECT * FROM sends WHERE day=? ORDER BY updated_at DESC LIMIT ?",
                        (day, limit),
                    ).fetchall()
                else:
                    rows = c.execute(
                        "SELECT * FROM sends ORDER BY updated_at DESC LIMIT ?", (limit,)
                    ).fetchall()
                return [dict(r) for r in rows]

        return self._retry(run)

    def purge_account(self, account_id: str) -> int:
        """删除账号时一并清掉它的发送记录，返回删除行数。

        留着也不会被调度（账号已不在配置里），但界面上的历史会挂着已删除账号的
        记录，用户会以为没删干净。
        """

        def run() -> int:
            with self._session() as c:
                cur = c.execute("DELETE FROM sends WHERE account_id=?", (account_id,))
                return int(cur.rowcount or 0)

        return self._retry(run)
