"""脚本 worker：调用外部命令，把目标信息通过环境变量传给它。

注意：command 来自环境变量，部署者自行负责其内容安全；本组件不拼接 shell 字符串。
"""
from __future__ import annotations

import os
import subprocess
import shlex

from core.config import env_secret
from core.models import Account, SendResult, Target
from core.workers.base import Worker


class ScriptWorker(Worker):
    name = "script"

    def health_check(self) -> tuple[bool, str]:
        cmd = env_secret(self.options.get("commandEnv", "SPARKFLOW_SCRIPT_CMD"))
        if not cmd:
            return False, "未配置脚本命令环境变量"
        try:
            argv = shlex.split(cmd)
        except ValueError as exc:
            return False, f"命令解析失败：{exc}"
        if not argv:
            return False, "命令为空"
        return True, "ok"

    def send(self, account: Account, target: Target) -> SendResult:
        ok, msg = self.health_check()
        if not ok:
            return SendResult(ok=False, evidence="none", detail=msg)
        argv = shlex.split(env_secret(self.options.get("commandEnv", "SPARKFLOW_SCRIPT_CMD")))
        env = dict(os.environ)
        env["SPARKFLOW_JOB_ACCOUNT"] = account.id
        env["SPARKFLOW_JOB_TARGET"] = target.id
        try:
            proc = subprocess.run(
                argv, env=env, capture_output=True, text=True, timeout=60, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return SendResult(ok=False, evidence="none", detail=f"执行失败：{type(exc).__name__}")
        if proc.returncode == 0:
            return SendResult(ok=True, evidence="receipt_only", detail="exit 0")
        return SendResult(ok=False, evidence="none", detail=f"exit {proc.returncode}")
