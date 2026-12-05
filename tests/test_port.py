"""端口可配置：三处必须联动，缺一处就装不上或图标打不开。

飞牛把端口拆成三个地方，必须同时指向同一个值：
  1. manifest 的 service_port —— 启动前做端口占用检查，并注入 TRIM_SERVICE_PORT
  2. docker-compose 的宿主机端口映射
  3. app/ui/config 的桌面入口 port —— 图标点开时的跳转端口
只改其中一处，结果分别是：装不上、容器起来了但打不开、图标跳去别的应用。
"""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FPK = ROOT / "fpk"
WIZARD = FPK / "wizard"


def _manifest() -> dict:
    out = {}
    for line in (FPK / "manifest").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _wizard_port_field(name: str):
    data = json.loads((WIZARD / name).read_text(encoding="utf-8"))
    for step in data:
        for item in step["items"]:
            if item.get("field") == "wizard_port":
                return item
    return None


class TestPortWiring(unittest.TestCase):
    def test_manifest_uses_wizard_variable(self):
        m = _manifest()
        self.assertEqual(m["service_port"], "${wizard_port}",
                         "service_port 必须用向导变量，否则用户改端口不生效")

    def test_manifest_declares_variable_support(self):
        m = _manifest()
        self.assertEqual(m["os_min_version"], "1.2.1200",
                         "向导变量端口需要 fnOS 1.2.1200+，最低版本必须同步声明")
        self.assertEqual(m["checkport"], "true",
                         "端口占用检查不能关，否则冲突时要靠用户自己猜")

    def test_compose_maps_host_port_from_environment(self):
        text = (FPK / "app" / "docker" / "docker-compose.yaml").read_text(encoding="utf-8")
        self.assertIn("${TRIM_SERVICE_PORT", text,
                      "compose 宿主机端口必须取 TRIM_SERVICE_PORT")
        self.assertRegex(text, r'"\$\{TRIM_SERVICE_PORT:-8787\}:8787"',
                         "容器内端口固定 8787，宿主机跟随变量并留默认值兜底")

    def test_desktop_entry_port_uses_same_variable(self):
        entry = json.loads((FPK / "app" / "ui" / "config").read_text(encoding="utf-8"))
        port = entry[".url"]["sparkkeeper.Application"]["port"]
        self.assertEqual(port, "${wizard_port}",
                         "桌面入口 port 必须跟 service_port 同一个变量")

    def test_container_port_matches_app_default(self):
        text = (FPK / "app" / "docker" / "docker-compose.yaml").read_text(encoding="utf-8")
        inner = re.search(r'"\$\{TRIM_SERVICE_PORT:-\d+\}:(\d+)"', text)
        self.assertIsNotNone(inner, "找不到容器内侧端口")
        app_py = (ROOT / "app" / "webui" / "app.py").read_text(encoding="utf-8")
        self.assertIn(f"port: int = {inner.group(1)}", app_py,
                      "容器内侧端口与 app 默认监听端口不一致")


class TestPortWizards(unittest.TestCase):
    def test_install_asks_for_port(self):
        field = _wizard_port_field("install")
        self.assertIsNotNone(field, "安装向导必须让用户填端口")
        self.assertEqual(field["type"], "text")
        self.assertNotEqual(field["initValue"], "", "要给默认值，减少用户负担")
        rules = field.get("rules") or []
        self.assertTrue(any("pattern" in r for r in rules), "端口字段要有格式校验")
        self.assertTrue(any(r.get("required") for r in rules), "端口不能留空")

    def test_default_port_is_8787(self):
        self.assertEqual(_wizard_port_field("install")["initValue"], "8787")

    def test_upgrade_also_asks_or_old_users_break(self):
        # 老版本没有 wizard_port，升级时变量缺失会让 service_port 解析成空值
        field = _wizard_port_field("upgrade")
        self.assertIsNotNone(field, "升级向导也必须收集 wizard_port，否则老用户升级后变量为空")
        self.assertEqual(field["initValue"], "8787", "老用户默认都是 8787，保持默认即可")

    def test_port_pattern_rejects_obvious_nonsense(self):
        pattern = next(r["pattern"] for r in _wizard_port_field("install")["rules"] if "pattern" in r)
        ok = re.compile(pattern)
        for good in ("8787", "18080", "12345", "1000", "65535"):
            self.assertTrue(ok.match(good), f"{good} 应该被接受")
        for bad in ("80", "abc", "8787.5", "", "-8787", "1234567", "999", "65536", "70000", "0"):
            self.assertFalse(ok.match(bad), f"{bad} 应该被拒绝")


if __name__ == "__main__":
    unittest.main()
