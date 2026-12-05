"""容器启动时校正配置：把旧版遗留配置升级成当前结构。

飞牛的 etc 目录是 bind mount，镜像里的默认配置只会在「文件不存在」时被复制。
老版本装过一次之后，那个 config.json 会一直留着，新版本读到的仍是旧数据
（demo-account / worker=noop / dispatch.window），页面表现为「配置里没有
抖音账号」，扫码登录与刷新火花状态两个按钮全灰（2026-12-04 现场）。

这里做五件保守的事，全部先改内存、校验通过后才备份并落盘：
1. 补齐被账号引用的 worker 定义（缺定义会被 _validate 拒绝启动）；
2. 清理账号里指向已不存在 target 的引用，并合并重复的 target（旧版保存接口
   每次保存都追加一份同名好友）；
3. 老配置里已有账号但全是非抖音账号时，追加一个 douyin-main（空数组不动，
   新装与用户主动清空都保持零账号，由用户在页面上自己新建）；
4. dispatch 的旧 window 归一为 dailyTime + maxAttemptsPerDay=3；
5. 通知凭据（Bark deviceKey / Webhook URL）搬到 var/secrets.json（0600）并从
   config.json 里删掉。

只在真的需要改时才写盘，避免每次启动都把文件改脏。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, "/app")

EXAMPLE = Path("/app/config.example.json")


def _backup(p: Path) -> Path:
    bak = p.with_name(p.name + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
    shutil.copy(p, bak)
    return bak


def _write(p: Path, data: dict) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def main() -> int:
    cfg = Path(os.getenv("SPARKFLOW_CONFIG_FILE", "/app/etc/config.json"))
    cfg.parent.mkdir(parents=True, exist_ok=True)

    if not cfg.exists():
        if EXAMPLE.exists():
            shutil.copy(EXAMPLE, cfg)
            print(f"[ensure_config] 首次启动，已复制默认配置到 {cfg}", flush=True)
        else:
            print(f"[ensure_config] 缺少默认配置模板 {EXAMPLE}", flush=True)
        return 0

    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("根节点不是对象")
    except Exception as exc:  # noqa: BLE001
        bak = _backup(cfg)
        if EXAMPLE.exists():
            shutil.copy(EXAMPLE, cfg)
            print(f"[ensure_config] 配置损坏（{exc}），已备份到 {bak} 并重置为默认", flush=True)
        return 0

    changed = False
    notes: list[str] = []

    # 1) worker 定义补齐
    workers = data.get("workers")
    if not isinstance(workers, dict):
        workers = data["workers"] = {}
        changed = True
    for acc in data.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        w = acc.get("worker") or "noop"
        if w not in workers:
            workers[w] = {"enabled": True}
            changed = True
            notes.append(f"补 worker 定义 {w}")
    if "douyin" not in workers:
        workers["douyin"] = {"enabled": True, "messages": ["在"]}
        changed = True
        notes.append("补 worker 定义 douyin")

    # 2) 清理失效的 target 引用
    targets = data.get("targets")
    if not isinstance(targets, list):
        targets = data["targets"] = []
        changed = True
    # 2.1) target 去重：旧版保存接口每次保存都追加一份同名好友（id 是好友名哈希），
    #      配置会无限膨胀，调度时同一好友还会被当成两个目标各发一次。
    seen_t: set[str] = set()
    deduped: list = []
    for t in targets:
        tid = t.get("id") if isinstance(t, dict) else None
        if not tid or tid in seen_t:
            continue
        seen_t.add(tid)
        deduped.append(t)
    if len(deduped) != len(targets):
        data["targets"] = targets = deduped
        changed = True
        notes.append("合并重复的好友目标")

    known = {t.get("id") for t in targets if isinstance(t, dict)}
    for acc in data.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        old = acc.get("targets") or []
        kept = [t for t in old if t in known]
        if kept != old:
            acc["targets"] = kept
            changed = True

    # 3) 只有「老配置里已经有账号、但没有抖音账号」才补一个（旧版示例配置
    #    demo-account / worker=noop 正是这种情况）。
    #    空数组是用户主动清空或新装默认值，必须尊重：既不造账号，也不让删掉的账号
    #    在重启后复活（0.2.0-30 起新装不内置账号）。
    accs = data.get("accounts")
    if not isinstance(accs, list):
        accs = data["accounts"] = []
        changed = True
    has_any = any(isinstance(a, dict) for a in accs)
    has_douyin = any(isinstance(a, dict) and a.get("worker") == "douyin" for a in accs)
    if has_any and not has_douyin:
        used = {a.get("id") for a in accs if isinstance(a, dict)}
        aid, n = "douyin-main", 2
        while aid in used:
            aid, n = f"douyin-main-{n}", n + 1
        accs.append(
            {
                "id": aid,
                "label": "抖音主号",
                "enabled": True,
                "worker": "douyin",
                "targets": [],
            }
        )
        changed = True
        notes.append(f"新增抖音账号 {aid}")

    # 4) dispatch 归一：一天一条
    dispatch = data.get("dispatch")
    if not isinstance(dispatch, dict):
        dispatch = data["dispatch"] = {}
        changed = True
    if "window" in dispatch:
        dispatch.pop("window", None)
        changed = True
        notes.append("旧时间窗转 dailyTime")
    if not isinstance(dispatch.get("dailyTime"), str):
        dispatch["dailyTime"] = "09:00"
        changed = True
    # 失败重试上限：老配置的 1 会在一次偶发失败后锁死当天，统一抬到 3
    try:
        attempts = int(dispatch.get("maxAttemptsPerDay", 0))
    except (TypeError, ValueError):
        attempts = 0
    if attempts < 3:
        dispatch["maxAttemptsPerDay"] = 3
        changed = True
        notes.append("失败重试上限调整为 3（已发送仍按天去重）")
    patrol = data.get("patrol")
    if isinstance(patrol, dict) and "offsetMinutesBeforeWindow" in patrol:
        patrol.pop("offsetMinutesBeforeWindow", None)
        changed = True

    # 5) 通知凭据搬出 config.json：etc 是用户会打开、备份、发给人看的目录，
    #    密钥混在里面等于明文扩散。搬到 var/secrets.json（0600）后再从配置里删掉。
    try:
        from core import secrets

        if secrets.migrate_from_config(data):
            changed = True
            notes.append("通知密钥移到 secrets.json")
    except Exception as exc:  # noqa: BLE001
        print(f"[ensure_config] 密钥迁移跳过：{type(exc).__name__}: {exc}", flush=True)

    if not changed:
        print("[ensure_config] 配置结构正常，无需迁移", flush=True)
        return 0

    # 落盘前先跑项目自己的校验，不合法就保持原文件不动
    try:
        from core.config import _validate

        _validate(data)
    except Exception as exc:  # noqa: BLE001
        print(f"[ensure_config] 迁移结果不合法，保持原配置：{exc}", flush=True)
        return 0

    bak = _backup(cfg)
    _write(cfg, data)
    detail = "；".join(notes) if notes else "字段归一"
    print(f"[ensure_config] 已迁移旧配置（备份 {bak}）：{detail}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
