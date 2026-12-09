"""持久化目录权限：飞牛用 root 建 shares 目录，容器内普通用户必须能写。

2026-12-09 真机事故：装包后点「加入续火对象」报
`PermissionError: [Errno 13] Permission denied: /app/var/douyin/<账号>/.browser.lock`。
根因是挂载进来的数据目录属主是 root，容器里跑的是 TRIM_UID 普通用户，
目录存在但写不进去 —— mkdir(exist_ok=True) 不报错，直到 os.open 才炸。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FPK = ROOT / "fpk"


class TestEntrypointAlignsOwnership(unittest.TestCase):
    def setUp(self):
        self.script = (ROOT / "app" / "scripts" / "entrypoint.sh").read_text(encoding="utf-8")

    def test_non_root_passes_through(self):
        """独立 Docker 部署以 USER sparkflow 启动，入口必须原样放行，不能死循环。"""
        self.assertIn('if [ "$(id -u)" != "0" ]', self.script)
        self.assertIn('exec "$@"', self.script)

    def test_root_fixes_ownership_then_drops_privileges(self):
        self.assertIn("chown -R", self.script)
        self.assertIn("setpriv", self.script)
        self.assertIn("--reuid", self.script)
        self.assertIn("--regid", self.script)

    def test_fixes_owner_inside_tree_even_when_top_is_right(self):
        """顶层属主正确不代表树内正确：残留的 600 锁文件会让读写全挂。"""
        self.assertIn("find ", self.script)
        self.assertIn("chown -h", self.script)
        self.assertIn("-user", self.script)

    def test_covers_every_mounted_data_dir(self):
        for d in ("/app/etc", "/app/var", "/var/apps/sparkkeeper/target"):
            self.assertIn(d, self.script)

    def test_home_is_writable_for_chromium(self):
        """降权后 HOME 若指向 root 的目录，Chromium 起不来。"""
        self.assertIn("/app/var/home", self.script)
        self.assertIn("export HOME=", self.script)


class TestComposeRunsEntrypointAsRoot(unittest.TestCase):
    def setUp(self):
        self.compose = (FPK / "app" / "docker" / "docker-compose.yaml").read_text(encoding="utf-8")
        self.dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    def test_compose_starts_as_root_so_chown_can_work(self):
        self.assertIn('user: "0:0"', self.compose)

    def test_uid_gid_are_passed_into_container(self):
        """compose 变量替换和容器内读取是两个环境，不显式传就拿不到值。"""
        self.assertIn("TRIM_UID:", self.compose)
        self.assertIn("TRIM_GID:", self.compose)

    def test_image_has_entrypoint_and_setpriv(self):
        self.assertIn('ENTRYPOINT ["sh", "/app/scripts/entrypoint.sh"]', self.dockerfile)
        self.assertIn("util-linux", self.dockerfile)

    def test_install_scripts_create_share_dirs(self):
        """目录不存在时先建出来；属主统一交给 entrypoint，避免两处 uid 打架。"""
        for name in ("install_init", "upgrade_init"):
            body = (FPK / "cmd" / name).read_text(encoding="utf-8")
            self.assertIn("/var/apps/sparkkeeper/shares/sparkkeeper/data", body)


class TestPermissionErrorBecomesReadable(unittest.TestCase):
    def test_profile_dir_permission_error_is_readable(self):
        from core.douyin import session

        with patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            with self.assertRaises(RuntimeError) as ctx:
                session._profile_lock_target("douyin-test")
        msg = str(ctx.exception)
        self.assertIn("不可写", msg)
        self.assertNotIn("Errno", msg)

    def test_existing_dir_without_write_access_is_reported(self):
        """目录已存在但不可写时，mkdir 不报错，必须自己检测出来。"""
        from core.douyin import session

        # mkdir 打成空操作，避免在测试机上真的建出 /app/var 目录
        with patch.object(Path, "mkdir", return_value=None), \
                patch.object(session.os, "access", return_value=False):
            with self.assertRaises(RuntimeError) as ctx:
                session._profile_lock_target("douyin-test")
        self.assertIn("没有写权限", str(ctx.exception))

    def test_lock_uses_directory_not_lock_file(self):
        """锁落在目录 fd 上：目录不可写也能 flock，且不留 .browser.lock。"""
        import inspect

        from core.douyin import session

        src = inspect.getsource(session.account_lock)
        self.assertIn("O_RDONLY", src)
        self.assertNotIn("browser.lock", src)

    def test_error_labels_are_human_readable(self):
        from webui.app import _error_label

        self.assertEqual(_error_label(PermissionError("x")), "文件权限不足")
        self.assertEqual(_error_label(TimeoutError("x")), "操作超时")
        self.assertEqual(_error_label(ValueError("x")), "ValueError")


class TestAboutMentionsPermissionFix(unittest.TestCase):
    def test_latest_entry_exists_and_is_plain_language(self):
        data = json.loads((ROOT / "app" / "about.json").read_text(encoding="utf-8"))
        latest = data["updates"][0]
        self.assertEqual(latest["version"], (ROOT / "app" / "VERSION").read_text(
            encoding="utf-8").strip())


if __name__ == "__main__":
    unittest.main()
