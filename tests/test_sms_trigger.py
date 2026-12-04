"""短信触发按钮的识别规则（纯逻辑，不需要浏览器）。

覆盖两类真实踩坑：
- 验证页上发短信的按钮叫「获取短信验证码」，旧实现把含"获取"的节点全排除，
  于是永远不发短信——用户症状就是"卡在获取短信验证码"；
- 按钮点下去后文字变成「重新获取(59s)」，里面没有"验证码/短信"，旧的关键词
  过滤会把它滤掉，导致把"已发出"误判成"没生效"而反复点击触发频控。
"""
from core.douyin.login import LoginSession


class TestIsTrigger:
    def test_获取短信验证码是触发按钮(self):
        assert LoginSession._is_trigger("获取短信验证码") is True

    def test_获取验证码是触发按钮(self):
        assert LoginSession._is_trigger("获取验证码") is True

    def test_发送短信也是触发按钮(self):
        assert LoginSession._is_trigger("发送短信") is True

    def test_重发是触发按钮(self):
        assert LoginSession._is_trigger("重新获取") is True

    def test_手机号提示不算按钮(self):
        # 「已发送至 138****8888」含"发送"，但它是说明文字，点了没反应
        assert LoginSession._is_trigger("已发送至138****8888") is False

    def test_普通选项不算按钮(self):
        assert LoginSession._is_trigger("接收短信验证码") is False
        assert LoginSession._is_trigger("使用密码验证") is False


class TestIsCooldown:
    def test_秒数倒计时是冷却(self):
        # 抖音真实文案（2026-12-04 现场）：「53s后重新发送」
        assert LoginSession._is_cooldown("53s后重新发送") is True
        assert LoginSession._is_cooldown("重新获取(59s)") is True
        assert LoginSession._is_cooldown("59秒后重试") is True

    def test_可点的按钮不是冷却(self):
        assert LoginSession._is_cooldown("获取短信验证码") is False
        assert LoginSession._is_cooldown("重新获取") is False


class TestLooksSent:
    def test_倒计时说明已发出(self):
        assert LoginSession._looks_sent(["重新获取(59s)"]) is True
        assert LoginSession._looks_sent(["重新获取（59秒）"]) is True

    def test_已发送文案说明已发出(self):
        assert LoginSession._looks_sent(["短信已发送"]) is True

    def test_原样按钮说明还没发(self):
        assert LoginSession._looks_sent(["获取短信验证码"]) is False
        assert LoginSession._looks_sent([]) is False
