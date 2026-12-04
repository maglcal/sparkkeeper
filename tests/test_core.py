import os
import tempfile
import unittest

from core import evidence as ev
from core.state import StateStore
from utils.timeutil import in_window


class TestEvidence(unittest.TestCase):
    def test_decide(self):
        self.assertEqual(ev.decide_status(False, "server_confirmed"), "failed")
        self.assertEqual(ev.decide_status(True, "receipt_only"), "sent")
        self.assertEqual(ev.decide_status(True, "none"), "needs_verification")


class TestWindow(unittest.TestCase):
    def test_normal_and_cross_midnight(self):
        class H:
            def __init__(self, h): self.hour = h
        self.assertTrue(in_window(H(10), 10, 18))
        self.assertFalse(in_window(H(18), 10, 18))
        self.assertTrue(in_window(H(23), 22, 6))
        self.assertTrue(in_window(H(3), 22, 6))
        self.assertFalse(in_window(H(12), 22, 6))


class TestState(unittest.TestCase):
    def test_claim_once_per_day_and_cas(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(os.path.join(d, "s.db"))
            self.assertTrue(store.claim("a", "t", "2026-12-03", 2))
            cur = store.get("a", "t", "2026-12-03")
            self.assertFalse(store.claim("a", "t", "2026-12-03", 2))  # in_flight
            self.assertTrue(store.finish("a", "t", "2026-12-03", cur["generation"], "sent", "receipt_only"))
            self.assertFalse(store.claim("a", "t", "2026-12-03", 2))  # sent 当天不再发
            # generation 不匹配 -> CAS 拒绝
            self.assertFalse(store.finish("a", "t", "2026-12-03", 999, "sent", "none"))


if __name__ == "__main__":
    unittest.main()
