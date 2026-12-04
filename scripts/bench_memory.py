# -*- coding: utf-8 -*-
"""内存基准：同一负载下对比 chromium / obscura 引擎的资源占用。

采样原理：两个引擎的进程命令行里都携带各自的 profile 目录
（Chromium: --user-data-dir；Obscura: --storage-dir），以 SPARKFLOW_PROFILE_ROOT
为锚点统计进程树内存，只算被测引擎，不误伤本机其他浏览器。

采样跑在独立子进程里（主进程被 Playwright 同步 API 占满 GIL，
线程采样会饿死）。负载：打开抖音精选页 -> 滚动浏览 -> 静置。

用法:
  python scripts/bench_memory.py <profile_root> <out.json>              # 跑负载+采样
  python scripts/bench_memory.py <profile_root> <samples.jsonl> --sample # 仅采样(子进程)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


def _norm(s: str) -> str:
    return s.replace("\\", "/").lower()


def run_sampler(profile_root: str, out_path: str) -> None:
    """子进程模式：每 500ms 采样一次写 jsonl，父进程退出后自己结束。"""
    import psutil

    parent = psutil.Process().parent()
    anchor = _norm(profile_root)
    with open(out_path, "w", encoding="utf-8") as f:
        while True:
            if parent is None or not parent.is_running():
                break
            total, total_uss, count = 0, 0, 0
            for proc in psutil.process_iter(["cmdline"]):
                try:
                    cl = proc.info["cmdline"] or []
                    if not any(anchor in _norm(a) for a in cl if isinstance(a, str)):
                        continue
                    total += proc.memory_info().rss
                    try:
                        total_uss += proc.memory_full_info().uss
                    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                        pass
                    count += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            f.write(json.dumps({"t": time.time(), "rss": total,
                                "uss": total_uss, "procs": count}) + "\n")
            f.flush()
            time.sleep(0.5)


def main() -> int:
    args = [a for a in sys.argv[1:]]
    if len(args) >= 3 and args[2] == "--sample":
        run_sampler(args[0], args[1])
        return 0
    assert len(args) >= 2, "用法: bench_memory.py <profile_root> <out.json>"

    profile_root, out_path = args[0], args[1]
    engine = os.environ.get("SPARKFLOW_ENGINE", "chromium")
    from core.douyin.session import open_browser

    samples_path = str(Path(out_path).with_suffix(".samples.jsonl"))
    sampler = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), profile_root,
         samples_path, "--sample"])

    t0 = time.time()
    marks = {}
    with open_browser("bench", headless=False, wait=0) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.douyin.com/jingxuan",
                  wait_until="domcontentloaded", timeout=60000)
        marks["loaded_s"] = round(time.time() - t0, 1)
        page.wait_for_timeout(8000)
        for _ in range(3):
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(1500)
        marks["browsed_s"] = round(time.time() - t0, 1)
        page.wait_for_timeout(20000)  # 静置期，看稳态
        marks["idle_s"] = round(time.time() - t0, 1)

    sampler.terminate()
    sampler.wait(timeout=5)

    samples = []
    for line in open(samples_path, encoding="utf-8"):
        try:
            samples.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    samples = [s for s in samples if s["rss"] > 0]
    if not samples:
        print("没有采到样本——profile 锚点没匹配上进程，检查 profile_root")
        return 4

    peak = max(samples, key=lambda s: s["rss"])
    idle_start = t0 + marks.get("browsed_s", 0)
    idle_samples = [s for s in samples if s["t"] >= idle_start + 5]
    steady = idle_samples[-1] if idle_samples else samples[-1]
    peak_u = max(samples, key=lambda s: s.get("uss", 0))
    result = {
        "engine": engine,
        "load_marks_s": marks,
        "peak_rss_mb": round(peak["rss"] / 1e6, 1),
        "peak_at_s": round(peak["t"] - t0, 1),
        "peak_procs": peak["procs"],
        "peak_uss_mb": round(peak_u.get("uss", 0) / 1e6, 1),
        "steady_rss_mb": round(steady["rss"] / 1e6, 1),
        "steady_uss_mb": round(steady.get("uss", 0) / 1e6, 1),
        "steady_procs": steady["procs"],
        "n_samples": len(samples),
    }
    print(json.dumps(result, ensure_ascii=False, indent=1))
    Path(out_path).write_text(json.dumps(result, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
