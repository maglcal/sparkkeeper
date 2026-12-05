"""通知凭据（Bark deviceKey / Webhook URL）单独存放，不写进 config.json。

为什么要拆开：config.json 落在飞牛 etc 共享目录，是用户会打开、编辑、备份、
贴给别人帮我看看的文件；凭据混在里面等于明文扩散。这里单独落到运行目录
（var，与 state.db 同级）的 secrets.json，写时 chmod 0600，目录 0700。

读取优先级（与 notifications.py 保持一致）：
    环境变量 > secrets.json > config.json（仅旧版本遗留，启动时会迁移走）
config.json 里只保留非敏感项（enabled / events / baseUrl / group / level / 变量名）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# 允许落盘的字段白名单：只认这两个通道的这两类凭据，别的键一律不写
_ALLOWED: dict[str, tuple[str, ...]] = {
    "bark": ("deviceKey",),
    "webhook": ("url",),
}


def secret_path() -> Path:
    """凭据文件位置。默认与 state.db 同目录，可用 SPARKFLOW_SECRET_FILE 覆盖。"""
    p = os.getenv("SPARKFLOW_SECRET_FILE", "").strip()
    if p:
        return Path(p)
    state = Path(os.getenv("SPARKFLOW_STATE_FILE", "data/state.db"))
    return state.with_name("secrets.json")


def _read_raw(strict: bool = False) -> dict[str, Any]:
    p = secret_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if strict:
            # 写之前读不出来就停手：宁可报错，也不要把已有凭据当成空表覆盖掉
            raise RuntimeError(f"凭据文件无法解析，已停止写入：{p}（{exc}）") from exc
        return {}
    return data if isinstance(data, dict) else {}


def load() -> dict[str, dict[str, str]]:
    """返回 {channel: {key: value}}；文件缺失/损坏时返回空表，不抛异常。

    读取路径必须容错：通知是后台路径，凭据文件坏了应该"发不出去并记日志"，
    而不是让整个发送流程抛异常。
    """
    raw = _read_raw()
    channels = raw.get("channels")
    if not isinstance(channels, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for name, conf in channels.items():
        if not isinstance(conf, dict):
            continue
        allowed = _ALLOWED.get(name, ())
        kept = {k: str(conf[k]) for k in allowed if str(conf.get(k) or "")}
        if kept:
            out[name] = kept
    return out


def _write(all_channels: dict[str, dict[str, str]]) -> None:
    p = secret_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(
        json.dumps({"version": 1, "channels": all_channels}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass  # Windows / 只读挂载：尽力而为，不影响功能
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def get(channel: str, key: str) -> str:
    return str(load().get(channel, {}).get(key) or "")


def put(channel: str, key: str, value: str) -> None:
    """写入或清除（value 为空即删除该键）；非白名单字段静默忽略。"""
    if key not in _ALLOWED.get(channel, ()):
        return
    all_channels = load()
    if secret_path().exists() and not all_channels:
        # 文件在但读不出通道（被改坏）时再确认一次，避免把别人的凭据覆盖掉
        _read_raw(strict=True)
    cur = all_channels.get(channel, {})
    value = str(value or "").strip()
    if value:
        cur[key] = value
        all_channels[channel] = cur
    else:
        cur.pop(key, None)
        if cur:
            all_channels[channel] = cur
        else:
            all_channels.pop(channel, None)
    _write(all_channels)


def migrate_from_config(config: dict) -> bool:
    """把旧版写在 config.json 里的凭据搬进 secrets.json 并从配置中删除。

    返回 True 表示 config 被改动过（调用方负责保存）。迁移是幂等的：
    已经有 secrets.json 值时以文件为准，配置里的旧值直接删掉不覆盖。
    """
    channels = ((config.get("notifications") or {}).get("channels") or {})
    changed = False
    for ch, keys in _ALLOWED.items():
        conf = channels.get(ch)
        if not isinstance(conf, dict):
            continue
        for key in keys:
            if key not in conf:
                continue
            legacy = str(conf.get(key) or "").strip()
            if legacy and not get(ch, key):
                put(ch, key, legacy)
            conf.pop(key, None)
            changed = True
    return changed
