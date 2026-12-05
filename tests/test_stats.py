"""匿名统计客户端：身份哈希、事件口径、上报分支。

口径以《appstats-接口接入规范》为准（私有文档），这里锁住四个容易改坏的点：
哈希格式与盐、install/update/open 的幂等、关闭开关零足迹、上报成功才出队。
"""
import hashlib
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from core import stats


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="spk-stats-")
        self._patches = [
            patch.dict(os.environ, {
                "SPARKFLOW_STATS_DIR": self.tmp,
                "SPARKFLOW_STATS_ENABLED": "",
            }),
        ]
        for p in self._patches:
            p.start()
        os.environ.pop("FNOS_DEVICE_SN", None)
        os.environ.pop("TRIM_DEVICE_SN", None)
        stats._fail_count = 0

    def tearDown(self):
        stats.shutdown()
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rows(self):
        with stats._db() as conn:
            return conn.execute(
                "SELECT type, version, from_version, client_date FROM outbox"
                " ORDER BY id").fetchall()


class TestIdentity(_Base):
    def test_machine_hash_shape(self):
        mh = stats.machine_hash()
        self.assertRegex(mh, r"^[0-9a-f]{32}$")
        code = stats.machine_code()
        expect = hashlib.sha256(
            (stats.APP_SALT + "‖" + code).encode("utf-8")).hexdigest()[:32]
        self.assertEqual(mh, expect)

    def test_salt_is_locked(self):
        # 换盐 = 全部实例身份重置，等同数据事故；这个值必须与 apps.yaml 一致
        self.assertEqual(stats.APP_SALT, "0275001e935c24cc84db7a21ad9162e1")

    def test_device_code_persists(self):
        first = stats.machine_code()
        second = stats.machine_code()
        self.assertEqual(first, second)
        self.assertTrue((self.tmp and os.path.isfile(os.path.join(self.tmp, "stats.db"))))


class TestEvents(_Base):
    def test_install_and_daily_open(self):
        self.assertEqual(stats.sync(include_open=True), 2)
        rows = self._rows()
        self.assertEqual([r[0] for r in rows], ["install", "open"])
        # 同一天再打开：open 不再重复，install 也不重复
        self.assertEqual(stats.sync(include_open=True), 0)
        self.assertEqual(len(self._rows()), 2)

    def test_startup_does_not_count_open(self):
        self.assertEqual(stats.sync(include_open=False), 1)
        self.assertEqual([r[0] for r in self._rows()], ["install"])

    def test_version_change_emits_update(self):
        stats.sync(include_open=False)
        with stats._db() as conn:
            conn.execute("UPDATE meta SET v='0.1.9' WHERE k='last_version'")
        self.assertEqual(stats.sync(include_open=False), 1)
        row = self._rows()[-1]
        self.assertEqual(row[0], "update")
        self.assertEqual(row[1], stats.VERSION)
        self.assertEqual(row[2], "0.1.9")

    def test_disabled_leaves_no_trace(self):
        with patch.dict(os.environ, {"SPARKFLOW_STATS_ENABLED": "0"}):
            self.assertFalse(stats.enabled())
            self.assertEqual(stats.sync(include_open=True), 0)
            self.assertEqual(stats.flush_once()["action"], "gate-closed")
        self.assertEqual(self._rows(), [])


class TestReport(_Base):
    def _queue(self, n=2):
        stats.sync(include_open=True)
        with stats._db() as conn:
            for i in range(n):
                conn.execute(
                    "INSERT INTO outbox(type, version, from_version, client_date, ts)"
                    " VALUES('open', ?, '', '2026-12-05', '2026-12-05T00:00:00+00:00')",
                    (stats.VERSION,))

    def test_body_whitelist(self):
        self._queue()
        with stats._db() as conn:
            cur = conn.execute(
                "SELECT id, type, version, from_version, client_date, ts FROM outbox")
            cols = ("id", "type", "version", "from_version", "client_date", "ts")
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        import json
        payload = json.loads(stats._build_body(rows, stats.machine_hash()))
        self.assertEqual(payload["app_id"], "sparkkeeper")
        self.assertEqual(payload["client"]["v"], stats.CLIENT_V)
        for ev in payload["events"]:
            self.assertEqual(
                set(ev), {"type", "machine_hash", "version", "client_date", "ts"})
            self.assertRegex(ev["machine_hash"], r"^[0-9a-f]{32}$")
            self.assertRegex(ev["client_date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_success_clears_queue(self):
        self._queue()
        with patch.object(stats, "_post", return_value=(204, None)):
            res = stats.flush_once()
        self.assertEqual(res["action"], "sent")
        self.assertEqual(self._rows(), [])

    def test_rejected_batch_is_dropped(self):
        self._queue()
        with patch.object(stats, "_post", return_value=(400, None)):
            res = stats.flush_once()
        self.assertEqual(res["action"], "dropped")
        self.assertEqual(self._rows(), [])

    def test_network_error_keeps_queue(self):
        self._queue()
        before = len(self._rows())
        with patch.object(stats, "_post", side_effect=OSError("boom")):
            res = stats.flush_once()
        self.assertEqual(res["action"], "retry")
        self.assertEqual(len(self._rows()), before)   # 队列原样保留待重试
        self.assertGreaterEqual(res["sleep"], 60)


if __name__ == "__main__":
    unittest.main()
