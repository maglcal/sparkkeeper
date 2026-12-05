# 上架截图专用：本地起 WebUI 并注入演示数据（全部为虚构内容，不含任何真实账号/昵称）。
import os
import sys
import time
import json
import shutil
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

BASE = ROOT / "store-demo"
if BASE.exists():
    shutil.rmtree(BASE)
( BASE / "etc").mkdir(parents=True)
( BASE / "var" / "logs").mkdir(parents=True)

os.environ["SPARKFLOW_CONFIG_FILE"] = str(BASE / "etc" / "config.json")
os.environ["SPARKFLOW_STATE_FILE"] = str(BASE / "var" / "state.db")
os.environ["SPARKFLOW_PROFILE_ROOT"] = str(BASE / "var" / "douyin")
os.environ["SPARKFLOW_LOG_DIR"] = str(BASE / "var" / "logs")
os.environ.pop("SPARKFLOW_UI_TOKEN", None)

cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
cfg["dispatch"]["enabled"] = True
cfg["dispatch"]["dailyTime"] = "09:30"
cfg["accounts"] = [
    {"id": "douyin-1", "label": "我的抖音", "enabled": True, "worker": "douyin",
     "targets": ["丶示例", "小澄", "晚风"]},
]
cfg["targets"] = [
    {"id": "丶示例", "label": "丶示例", "enabled": True, "payload": {"text": "在"}},
    {"id": "小澄", "label": "小澄", "enabled": True, "payload": {"text": "记得续火花哦"}},
    {"id": "晚风", "label": "晚风", "enabled": True, "payload": {"text": "晚上好"}},
]
(BASE / "etc" / "config.json").write_text(
    json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

# 浏览器 profile 出现内容即视为已登录（截图演示用，不含任何真实登录态）
from core.douyin.session import profile_path  # noqa: E402
pp = profile_path("douyin-1")
pp.mkdir(parents=True, exist_ok=True)
(pp / "demo-marker").write_text("douyin-1", encoding="utf-8")

# 历史记录：往 sends 表灌演示行
from core.state import StateStore  # noqa: E402
StateStore()  # 建库建表
conn = sqlite3.connect(BASE / "var" / "state.db")
rows = []
today = time.strftime("%Y-%m-%d")
y = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
for day in (today, y):
    for tid, name in (("丶示例", "丶示例"), ("小澄", "小澄"), ("晚风", "晚风")):
        rows.append(("douyin-1", tid, day, "sent", "page_echo", 1, 1,
                     f"已发送给 {name}，回读火花连续 {32 if tid=='丶示例' else 7 if tid=='小澄' else 3} 天",
                     day + " 09:30:0" + str(len(rows) % 9)))
conn.executemany(
    "INSERT OR IGNORE INTO sends(account_id,target_id,day,status,evidence,attempts,"
    "generation,detail,updated_at) VALUES(?,?,?,?,?,?,?,?,?)", rows)
conn.commit()
conn.close()

from webui.app import _streak_jobs, run_web_app  # noqa: E402
_streak_jobs["douyin-1"] = {
    "accountId": "douyin-1", "status": "done", "finishedAt": time.time(),
    "detail": "读取完成，共 3 个会话",
    "conversations": [
        {"name": "丶示例", "days": 32, "lit": True},
        {"name": "小澄", "days": 7, "lit": True},
        {"name": "晚风", "days": 3, "lit": True},
        {"name": "南屿", "days": 0, "lit": False},
    ],
}
run_web_app("127.0.0.1", 8796)
