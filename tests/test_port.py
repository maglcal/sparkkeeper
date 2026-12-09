"""飞牛统一网关接线：不得发布 TCP 端口，Socket 与桌面入口必须一致。"""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FPK = ROOT / "fpk"


def _manifest() -> dict:
    out = {}
    for line in (FPK / "manifest").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


class TestGatewayWiring(unittest.TestCase):
    def setUp(self):
        self.compose = (FPK / "app" / "docker" / "docker-compose.yaml").read_text(encoding="utf-8")
        self.entry = json.loads((FPK / "app" / "ui" / "config").read_text(encoding="utf-8"))[
            ".url"
        ]["sparkkeeper.Application"]

    def test_no_tcp_port_is_published(self):
        self.assertNotRegex(self.compose, r"(?m)^\s*ports\s*:")
        self.assertNotIn(":8787", self.compose)

    def test_gateway_socket_is_mounted_and_configured(self):
        self.assertIn('SPARKFLOW_GATEWAY_MODE: "1"', self.compose)
        self.assertIn("SPARKFLOW_GATEWAY_SOCKET: /var/apps/sparkkeeper/target/app.sock", self.compose)
        self.assertIn("${TRIM_APPDEST}:/var/apps/sparkkeeper/target", self.compose)

    def test_desktop_entry_uses_gateway(self):
        self.assertEqual(self.entry["gatewayPrefix"], "/app/sparkkeeper")
        self.assertEqual(self.entry["gatewaySocket"], "app.sock")
        self.assertEqual(self.entry["url"], "/app/sparkkeeper")
        self.assertFalse(self.entry["allUsers"])

    def test_manifest_does_not_declare_public_service_port(self):
        manifest = _manifest()
        self.assertNotIn("service_port", manifest)
        self.assertEqual(manifest["disable_authorization_path"], "false")

    def test_install_wizard_does_not_ask_for_public_port(self):
        wizard = json.loads((FPK / "wizard" / "install").read_text(encoding="utf-8"))
        fields = [item.get("field") for step in wizard for item in step["items"]]
        self.assertNotIn("wizard_port", fields)


if __name__ == "__main__":
    unittest.main()
