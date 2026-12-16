"""WebUI 安全边的回归测试：跨站写、令牌模式、账号名净化、删除连带清登录态。

2026-12-05 审查结论：控制台默认"内网 IP 即信任"，而写接口没有同源校验，
局域网里任意网页都能往 NAS 的 8787 端口发 text/plain 的简单请求（不受预检
拦截）去建账号、触发发送；账号名还会未经转义拼进 <option>（实测能执行脚本）。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from webui.app import _clean_label, _cookie_token, AUTH_COOKIE, app

STATIC = Path(__file__).resolve().parents[1] / "app" / "webui" / "static"
JS = (STATIC / "app.js").read_text(encoding="utf-8")

TOKEN = "test-token-123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    cfg = json.loads(
        (Path(__file__).resolve().parents[1] / "config.example.json").read_text(encoding="utf-8")
    )
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("SPARKFLOW_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("SPARKFLOW_STATE_FILE", str(tmp_path / "state.db"))
    monkeypatch.setenv("SPARKFLOW_PROFILE_ROOT", str(tmp_path / "douyin"))
    monkeypatch.setenv("SPARKFLOW_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("SPARKFLOW_SECRET_FILE", str(tmp_path / "secrets.json"))
    monkeypatch.setenv("SPARKFLOW_UI_TOKEN", TOKEN)
    return {"tmp": tmp_path, "config": cfg_path}


@pytest.fixture()
def client(env):
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- 跨站写（CSRF）
def test_cross_origin_write_is_rejected(client):
    r = client.post(
        "/api/accounts",
        headers={**AUTH, "Origin": "https://evil.example"},
        json={"label": "被 CSRF 建的账号"},
    )
    assert r.status_code == 403, "外站 Origin 的写请求必须拒绝"


def test_null_origin_write_is_rejected(client):
    r = client.post(
        "/api/accounts",
        headers={**AUTH, "Origin": "null"},
        json={"label": "沙箱页"},
    )
    assert r.status_code == 403


def test_sec_fetch_cross_site_write_is_rejected(client):
    r = client.post(
        "/api/accounts",
        headers={**AUTH, "Sec-Fetch-Site": "cross-site"},
        json={"label": "无 Origin 的跨站请求"},
    )
    assert r.status_code == 403


def test_same_origin_write_is_accepted(client):
    r = client.post(
        "/api/accounts",
        headers={**AUTH, "Origin": "http://testserver"},
        json={"label": "正常账号"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["label"] == "正常账号"


def test_read_stays_open_for_cross_origin(client):
    """读接口不要求同源：<img> 之类没法带 Origin，收紧没意义还会误伤。"""
    r = client.get("/api/status", headers={**AUTH, "Origin": "https://evil.example"})
    assert r.status_code == 200


def test_write_rejected_without_token(client):
    r = client.post("/api/accounts", headers={"Origin": "http://testserver"}, json={"label": "x"})
    assert r.status_code == 401


def test_missing_token_fails_closed_even_for_private_client(env, monkeypatch):
    """公网端口映射后来源也会变成私网，IP 不能作为鉴权依据。"""
    from fastapi.testclient import TestClient

    monkeypatch.delenv("SPARKFLOW_UI_TOKEN")
    with TestClient(app) as c:
        assert c.get("/api/status").status_code == 401
        assert c.post("/api/accounts", json={"label": "匿名账号"}).status_code == 401
        assert c.get("/static/app.js").status_code == 401


def test_static_assets_send_no_cache(client):
    """静态 CSS/JS 必须每次回源验证（2026-12-16 测试包六现场）。

    index.html 有 no-cache、style.css 没有：升级后 WebView 里 HTML 是新的、
    CSS 还是缓存的旧版，新加的 .h2-slot 竖排规则不生效，刷新按钮和提示
    挤在同一行。StaticFiles 默认不发 Cache-Control，必须显式补上。
    """
    for path in ("/static/style.css", "/static/app.js"):
        r = client.get(path, headers=AUTH)
        assert r.status_code == 200, path
        assert r.headers.get("Cache-Control") == "no-cache", (
            f"{path} 缺 Cache-Control: no-cache，浏览器会按启发式缓存旧文件"
        )


def test_gateway_admin_can_use_prefixed_api(env, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SPARKFLOW_GATEWAY_MODE", "1")
    headers = {
        "X-Trim-Userid": "1000",
        "X-Trim-Username": "admin",
        "X-Trim-Isadmin": "true",
        "Origin": "http://testserver",
    }
    with TestClient(app) as c:
        r = c.post("/app/sparkkeeper/api/accounts", headers=headers, json={"label": "网关账号"})
        assert r.status_code == 200, r.text
        assert c.get("/app/sparkkeeper/api/status", headers=headers).status_code == 200
        assert c.get("/app/sparkkeeper/static/app.js", headers=headers).status_code == 200


def test_gateway_allows_write_when_gateway_rewrites_host(env, monkeypatch):
    """飞牛网关转发到 Unix Socket 会改写 Host，Origin 仍是用户真实地址。

    这种情况下 Origin 与 Host 天然不一致，不能判成跨站——否则保存设置、
    加入续火对象、启动执行这些写操作全部 403（0.1.2 实测踩到）。
    """
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SPARKFLOW_GATEWAY_MODE", "1")
    headers = {
        "X-Trim-Userid": "1000",
        "X-Trim-Username": "admin",
        "X-Trim-Isadmin": "true",
        "Origin": "http://nas.example.com:5666",
        "Host": "127.0.0.1:8787",
        "Sec-Fetch-Site": "same-origin",
    }
    with TestClient(app) as c:
        r = c.post("/app/sparkkeeper/api/accounts", headers=headers, json={"label": "网关写"})
        assert r.status_code == 200, r.text


def test_gateway_rejects_cross_site_write(env, monkeypatch):
    """网关模式仍要挡真跨站：浏览器外站 POST 带 Sec-Fetch-Site: cross-site。"""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SPARKFLOW_GATEWAY_MODE", "1")
    headers = {
        "X-Trim-Userid": "1000",
        "X-Trim-Username": "admin",
        "X-Trim-Isadmin": "true",
        "Origin": "https://evil.example",
        "Sec-Fetch-Site": "cross-site",
    }
    with TestClient(app) as c:
        r = c.post("/app/sparkkeeper/api/accounts", headers=headers, json={"label": "csrf"})
        assert r.status_code == 403


def test_gateway_rejects_non_admin_and_missing_identity(env, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SPARKFLOW_GATEWAY_MODE", "1")
    with TestClient(app) as c:
        assert c.get("/app/sparkkeeper/api/status").status_code == 401
        r = c.get("/app/sparkkeeper/api/status", headers={
            "X-Trim-Userid": "1001", "X-Trim-Username": "user", "X-Trim-Isadmin": "false",
        })
        assert r.status_code == 401


def test_gateway_accepts_numeric_admin_flag(env, monkeypatch):
    """有的系统版本把管理员标记成 1 而不是 true，认死 true 会让管理员进不去。"""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SPARKFLOW_GATEWAY_MODE", "1")
    headers = {"X-Trim-Userid": "1000", "X-Trim-Username": "admin", "X-Trim-Isadmin": "1"}
    with TestClient(app) as c:
        assert c.get("/app/sparkkeeper/api/status", headers=headers).status_code == 200


def test_gateway_non_admin_gets_readable_page(env, monkeypatch):
    """桌面入口是浏览器直开页面：给说明页，别在窗口里甩一段 JSON。"""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SPARKFLOW_GATEWAY_MODE", "1")
    headers = {"X-Trim-Userid": "1001", "X-Trim-Username": "user", "X-Trim-Isadmin": "false",
               "Accept": "text/html"}
    with TestClient(app) as c:
        r = c.get("/app/sparkkeeper/", headers=headers)
        assert r.status_code == 403
        assert "管理员" in r.text and "<html" in r.text.lower()


def test_gateway_prefix_reaches_image_routes(env, monkeypatch):
    """前缀改写必须保留查询串并命中真实路由，否则二维码图片会落到网关 404。"""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SPARKFLOW_GATEWAY_MODE", "1")
    headers = {"X-Trim-Userid": "1000", "X-Trim-Username": "admin", "X-Trim-Isadmin": "true"}
    with TestClient(app) as c:
        r = c.get("/app/sparkkeeper/api/douyin/login/qr/nosuchtoken?v=1", headers=headers)
        assert r.status_code == 404
        assert r.json()["detail"] == "二维码还没生成", "请求没进到业务路由（被前缀吞了）"


def test_frontend_resolves_qr_and_screen_under_app_base():
    """服务端给的是站点根路径，前端必须补上应用前缀，否则网关下二维码/验证画面全 404。"""
    assert "appAsset(s.qrUrl)" in JS
    assert "appAsset(s.screenUrl)" in JS
    assert "src = `${s.qrUrl}" not in JS
    assert "src = `${s.screenUrl}" not in JS


# ---------------------------------------------------------------- 令牌模式（cookie）
def test_token_bootstrap_sets_cookie_and_redirects(client):
    r = client.get(f"/?token={TOKEN}", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    assert AUTH_COOKIE in r.cookies or "set-cookie" in {k.lower() for k in r.headers}


def test_cookie_grants_access_without_header(env):
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        c.get(f"/?token={TOKEN}", follow_redirects=False)
        r = c.get("/api/status")  # 不带 Authorization
        assert r.status_code == 200, "扫码/图片请求只能靠 cookie，必须放行"


def test_wrong_token_returns_login_page(env):
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        r = c.get("/?token=wrong")
        assert r.status_code == 401
        assert "访问令牌" in r.text


def test_cookie_is_hmac_not_raw_token(env):
    assert _cookie_token(TOKEN) != TOKEN
    assert len(_cookie_token(TOKEN)) == 64
    assert _cookie_token(TOKEN) != _cookie_token(TOKEN + "x"), "换令牌后旧 cookie 必须失效"


def test_plain_page_requires_cookie(client):
    r = client.get("/")
    assert r.status_code == 401
    r = client.get("/", headers=AUTH)
    assert r.status_code == 200
    assert "火花管家" in r.text or "sparkkeeper" in r.text


# ---------------------------------------------------------------- 账号名净化
def test_label_strips_control_and_limits_length():
    assert _clean_label("  a\nb\tc  ") == "a b c"
    assert len(_clean_label("长" * 100)) == 32
    assert _clean_label("\u200b") == "", "零宽字符应被视为空名"
    assert _clean_label(None) == ""


def test_create_account_clamps_label(client):
    r = client.post(
        "/api/accounts",
        headers=AUTH,
        json={"label": "<img src=x onerror=alert(1)>" + "长" * 40},
    )
    assert r.status_code == 200
    label = r.json()["label"]
    assert len(label) == 32
    assert not label.startswith(" ")


def test_account_option_is_escaped_in_frontend():
    assert "escapeHtml(a.label || a.id)" in JS, "账号名必须转义后再拼 option"
    assert "escapeHtml(a.id)" in JS
    assert "`<option value=\"${a.id}\">${a.label" not in JS, "旧的未转义模板必须消失"


# ---------------------------------------------------------------- 删除账号连带清登录态
@pytest.fixture()
def profile_root(env, monkeypatch):
    from core.douyin import session as S

    root = env["tmp"] / "douyin"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(S, "DEFAULT_PROFILE_ROOT", str(root))
    return root


def test_delete_account_removes_profile(client, profile_root):
    aid = client.post("/api/accounts", headers=AUTH, json={"label": "待删"}).json()["id"]
    pdir = profile_root / aid
    pdir.mkdir(parents=True)
    (pdir / "Default").write_text("cookies", encoding="utf-8")

    r = client.delete(f"/api/accounts/{aid}", headers=AUTH)
    assert r.status_code == 200, r.text
    assert r.json()["removedProfile"] is True
    assert not pdir.exists(), "登录态必须真删，不能只改配置"

    cfg = json.loads(Path(os.environ["SPARKFLOW_CONFIG_FILE"]).read_text(encoding="utf-8"))
    assert aid not in [a["id"] for a in cfg["accounts"]]


def test_delete_blocked_while_browser_busy(client, profile_root):
    from core.douyin import session as S

    aid = client.post("/api/accounts", headers=AUTH, json={"label": "扫码中"}).json()["id"]
    with S._LOCKS_GUARD:
        lock = S._LOCKS.setdefault(aid, threading.Lock())
    assert lock.acquire(blocking=False)
    try:
        r = client.delete(f"/api/accounts/{aid}", headers=AUTH)
        assert r.status_code == 409, "扫码/抓取进行中不能删，否则 profile 会删成半截"
    finally:
        lock.release()

    cfg = json.loads(Path(os.environ["SPARKFLOW_CONFIG_FILE"]).read_text(encoding="utf-8"))
    assert aid in [a["id"] for a in cfg["accounts"]], "被拒绝时配置必须原样保留"


def test_delete_purges_history(client, profile_root, env):
    from core.state import StateStore

    aid = client.post("/api/accounts", headers=AUTH, json={"label": "有历史"}).json()["id"]
    store = StateStore(str(env["tmp"] / "state.db"))
    store.claim(aid, "dy-x", "2026-12-05", 3)
    assert store.history() != []

    assert client.delete(f"/api/accounts/{aid}", headers=AUTH).status_code == 200
    assert StateStore(str(env["tmp"] / "state.db")).history() == []


def test_remove_profile_refuses_root(profile_root):
    """账号 id 净化后为空时会指向 profile 根目录本身，必须拒绝而不是清空全部登录态。"""
    from core.douyin import session as S

    (profile_root / "keep").mkdir()
    with pytest.raises(ValueError):
        S.remove_profile("")
    assert (profile_root / "keep").exists()
