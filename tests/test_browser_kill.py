"""取消登录时直接结束浏览器进程（2026-12-07）。

背景：点「重新开始」后如果只立个取消标志，旧线程要等当前 goto/wait
（最长 45 秒）返回才释放浏览器槽位，新会话卡在"槽位被占用"上干等。
正确做法：cancel 直接杀掉该账号 profile 的浏览器进程，旧线程立刻
TargetClosed 收尾释放槽位。
"""
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from core.douyin import session as S


class TestFindBrowserPids(unittest.TestCase):
    def _find(self, lines):
        with mock.patch.object(S, "_iter_cmdlines", lambda: iter(lines)):
            return S.find_browser_pids("acc-a")

    def test_matches_profile_path_only(self):
        needle = str(S.profile_path("acc-a"))
        pids = self._find([
            (101, f"chrome --user-data-dir={needle} --no-sandbox"),
            (102, "/usr/bin/python app.py"),
            (103, f"chrome --user-data-dir={needle}-other"),
            (104, "chrome --user-data-dir=/app/var/douyin/other-acc"),
        ])
        # 只命中 profile 路径完全一致的那个；别的浏览器/进程不能碰
        self.assertEqual(pids, [101])

    def test_excludes_own_process(self):
        needle = str(S.profile_path("acc-a"))
        pids = self._find([(os.getpid(), f"python -m pytest {needle}")])
        self.assertEqual(pids, [], "自己进程的命令行不能算浏览器")


class TestKillBrowser(unittest.TestCase):
    def test_no_browser_returns_zero(self):
        with mock.patch.object(S, "find_browser_pids", lambda acc: []):
            self.assertEqual(S.kill_browser("acc"), 0)

    def test_terminates_matched_process(self):
        # 真起一个进程，验证 kill_browser 能把它结束掉（跨平台：
        # POSIX 收 SIGTERM，Windows 上 os.kill 走 TerminateProcess）
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            with mock.patch.object(S, "find_browser_pids", lambda acc: [proc.pid]):
                n = S.kill_browser("acc", term_wait=2.0)
            self.assertEqual(n, 1)
            deadline = time.time() + 5
            while time.time() < deadline and proc.poll() is None:
                time.sleep(0.1)
            self.assertIsNotNone(proc.poll(), "进程没被结束掉")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_dead_process_does_not_crash(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=5)
        with mock.patch.object(S, "find_browser_pids", lambda acc: [proc.pid]):
            # 进程已退出：发信号会 OSError，但整体不该炸
            n = S.kill_browser("acc", term_wait=0.2)
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
