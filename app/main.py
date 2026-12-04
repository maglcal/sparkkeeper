"""CLI 入口：与上游 main.py 保持相似的开关风格（--doTask / --patrol / --web）。"""
from __future__ import annotations

import argparse

from utils.logging import setup_logging

setup_logging()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="sparkflow-nas 通用定时调度骨架")
    p.add_argument("--doTask", action="store_true", help="立即执行一轮调度")
    p.add_argument("--force", action="store_true", help="忽略发送窗口（配合 --doTask）")
    p.add_argument("--patrol", action="store_true", help="只运行只读巡查")
    p.add_argument("--web", action="store_true", help="启动 Web 控制台")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    return p


def main() -> int:
    args = build_parser().parse_args()
    from core.config import load_config

    config = load_config()

    if args.patrol:
        from core.patrol import run_patrol
        from core.workers.registry import WorkerRegistry

        report = run_patrol(config, WorkerRegistry(config))
        print(f"巡查 {'通过' if report.ok else '未通过'}，检查账号 {report.checked_accounts} 个")
        for issue in report.issues:
            print(f"  [{issue.account_id}] {issue.kind}: {issue.detail}")
        return 0 if report.ok else 1

    if args.doTask:
        from core.dispatcher import run_tasks

        run_tasks(config, force=args.force)
        return 0

    if args.web:
        from webui.app import run_web_app
        import os

        run_web_app(
            host=args.host or os.getenv("SPARKFLOW_UI_HOST", "0.0.0.0"),
            port=args.port or int(os.getenv("SPARKFLOW_UI_PORT", "8787")),
        )
        return 0

    build_parser().print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
