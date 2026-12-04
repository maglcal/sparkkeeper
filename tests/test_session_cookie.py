"""登录态磁盘探测：不启动浏览器也能判断是否已登录。

4G 主机上起一次 Chromium 就是几百 MB，控制台查登录态必须能走 SQLite 只读路径。
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.douyin import session as S


class TestSessionCookieOnDisk(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = S.DEFAULT_PROFILE_ROOT
        S.DEFAULT_PROFILE_ROOT = self._tmp.name

    def tearDown(self):
        S.DEFAULT_PROFILE_ROOT = self._saved
        self._tmp.cleanup()

    def _write_cookies(self, names, *, sub="Default/Network"):
        d = Path(self._tmp.name) / "acc" / sub
        d.mkdir(parents=True, exist_ok=True)
        db = d / "Cookies"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE cookies (name TEXT, value TEXT)")
        con.executemany("INSERT INTO cookies VALUES (?, 'x')", [(n,) for n in names])
        con.commit()
        con.close()
        return db

    def test_session_cookie_means_logged_in(self):
        self._write_cookies(["passport_csrf_token", "sessionid"])
        self.assertIs(S.has_session_cookie_on_disk("acc"), True)

    def test_only_csrf_is_not_logged_in(self):
        # passport_csrf_token 未登录时也有，不能当登录标志
        self._write_cookies(["passport_csrf_token"])
        self.assertIs(S.has_session_cookie_on_disk("acc"), False)

    def test_missing_db_is_not_logged_in(self):
        self.assertIs(S.has_session_cookie_on_disk("nobody"), False)

    def test_legacy_cookie_path(self):
        self._write_cookies(["sid_tt"], sub="Default")
        self.assertIs(S.has_session_cookie_on_disk("acc"), True)

    def test_unreadable_db_returns_none(self):
        d = Path(self._tmp.name) / "acc" / "Default" / "Network"
        d.mkdir(parents=True)
        (d / "Cookies").write_bytes(b"not a sqlite file")
        # 读不了要返回 None，让调用方回退到起浏览器确认，而不是误判未登录
        self.assertIsNone(S.has_session_cookie_on_disk("acc"))


if __name__ == "__main__":
    unittest.main()
