import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import scheduler_status as S


class TestSchedulerHeartbeat(unittest.TestCase):
    def test_write_and_read(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "scheduler-heartbeat.json"
            with patch.dict(os.environ, {"SPARKFLOW_SCHEDULER_HEARTBEAT": str(p)}):
                S.write_heartbeat({"pid": 123, "dailyTime": "14:40", "running": True})
                data = S.read_heartbeat()
            self.assertIsNotNone(data)
            self.assertEqual(data["pid"], 123)
            self.assertEqual(data["dailyTime"], "14:40")
            self.assertIn("updatedAt", data)

    def test_missing_and_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "missing.json"
            with patch.dict(os.environ, {"SPARKFLOW_SCHEDULER_HEARTBEAT": str(p)}):
                self.assertIsNone(S.read_heartbeat())
                p.write_text("not-json", encoding="utf-8")
                self.assertIsNone(S.read_heartbeat())


if __name__ == "__main__":
    unittest.main()
