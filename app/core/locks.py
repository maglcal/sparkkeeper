"""进程内账号锁：同一账号的发送、巡查、worker 健康检查互斥。

容器化单进程场景用 threading.Lock 足够；多进程场景应替换为文件锁或 Redis 锁，
见 docs/compatibility.md。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator


class AccountLocks:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    def _for(self, account_id: str) -> threading.RLock:
        with self._guard:
            lock = self._locks.get(account_id)
            if lock is None:
                lock = threading.RLock()
                self._locks[account_id] = lock
            return lock

    @contextmanager
    def acquire(self, account_id: str, timeout: float = 30) -> Iterator[bool]:
        lock = self._for(account_id)
        ok = lock.acquire(timeout=timeout)
        try:
            yield ok
        finally:
            if ok:
                lock.release()
