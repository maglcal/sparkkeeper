"""状态存储：SQLite，带 generation CAS 与"当天只发一次"约束。

设计要点（对齐上游）：
- 每个 (account_id, target_id, day) 只有一条记录，唯一索引保证幂等。
- claim 用 generation 比较并交换（CAS），避免并发 worker 重复处理同一目标。
- 不确定结果落 needs_verification，当天不再自动重发。
- attempts 受 maxAttemptsPerDay 限制。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class StateStore:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.getenv("SPARKFLOW_STATE_FILE", "data/state.db")
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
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

    def _init(self) -> None:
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
        with self._session() as c:
            row = c.execute(
                "SELECT * FROM sends WHERE account_id=? AND target_id=? AND day=?",
                (account_id, target_id, day),
            ).fetchone()
            return dict(row) if row else None

    def claim(self, account_id: str, target_id: str, day: str, max_attempts: int) -> bool:
        """原子占位：不存在则插入 in_flight；存在且可重试则 generation+1 占位。"""
        with self._session() as c:
            row = c.execute(
                "SELECT status, attempts, generation FROM sends WHERE account_id=? AND target_id=? AND day=?",
                (account_id, target_id, day),
            ).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO sends(account_id,target_id,day,status,attempts,generation) VALUES(?,?,?,'in_flight',1,1)",
                    (account_id, target_id, day),
                )
                return True
            if row["status"] in ("sent", "needs_verification"):
                return False
            if row["attempts"] >= max_attempts:
                return False
            if row["status"] == "in_flight":
                return False
            cur = c.execute(
                """UPDATE sends SET status='in_flight', attempts=attempts+1,
                   generation=generation+1, updated_at=datetime('now')
                   WHERE account_id=? AND target_id=? AND day=? AND generation=?""",
                (account_id, target_id, day, row["generation"]),
            )
            return cur.rowcount == 1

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
        with self._session() as c:
            cur = c.execute(
                """UPDATE sends SET status=?, evidence=?, detail=?, updated_at=datetime('now')
                   WHERE account_id=? AND target_id=? AND day=? AND generation=? AND status='in_flight'""",
                (status, evidence, detail[:500], account_id, target_id, day, generation),
            )
            return cur.rowcount == 1

    def release(self, account_id: str, target_id: str, day: str, generation: int) -> None:
        """worker 异常时回退 in_flight，允许后续重试。"""
        with self._session() as c:
            c.execute(
                """UPDATE sends SET status='failed', updated_at=datetime('now')
                   WHERE account_id=? AND target_id=? AND day=? AND generation=? AND status='in_flight'""",
                (account_id, target_id, day, generation),
            )

    def history(self, day: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._session() as c:
            if day:
                rows = c.execute(
                    "SELECT * FROM sends WHERE day=? ORDER BY updated_at DESC LIMIT ?", (day, limit)
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM sends ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]
