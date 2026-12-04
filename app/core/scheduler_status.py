"""调度器心跳：让控制台能区分「配置正确」与「定时进程真的在运行」。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def heartbeat_path() -> Path:
    explicit = os.getenv("SPARKFLOW_SCHEDULER_HEARTBEAT", "").strip()
    if explicit:
        return Path(explicit)
    state_file = Path(os.getenv("SPARKFLOW_STATE_FILE", "data/state.db"))
    return state_file.parent / "scheduler-heartbeat.json"


def write_heartbeat(payload: dict[str, Any]) -> None:
    p = heartbeat_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {"updatedAt": time.time(), **payload}
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def read_heartbeat() -> dict[str, Any] | None:
    p = heartbeat_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None
