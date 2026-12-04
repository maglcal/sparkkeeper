from __future__ import annotations

import logging
import os
import sys
from pathlib import Path


def setup_logging(name: str = "sparkflow") -> logging.Logger:
    """配置根 logger。

    必须配根而不是配一个叫 sparkflow 的具名 logger：各模块用的是
    get_logger("douyin.login") 这种子名字，它们没有自己的 handler，
    只会往根 logger 冒泡；根没配 handler 就等于全部丢弃（INFO 完全不出现，
    WARNING 以上走 lastResort 打 stderr）。这个坑让容器里的登录流程整段静默过。
    """
    root = logging.getLogger()
    if root.handlers:
        return logging.getLogger(name)
    level = os.getenv("SPARKFLOW_LOG_LEVEL", "INFO").upper()
    root.setLevel(getattr(logging, level, logging.INFO))
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)

    # 飞牛原生插件场景：平台提供 TRIM_TEMP_LOGFILE 收集用户可见错误
    trim_log = os.getenv("TRIM_TEMP_LOGFILE", "").strip()
    if trim_log:
        try:
            path = Path(trim_log)
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(path, encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError:
            root.warning("无法写入 TRIM_TEMP_LOGFILE，仅输出到 stdout")

    log_dir = os.getenv("SPARKFLOW_LOG_DIR", "").strip()
    if log_dir:
        try:
            path = Path(log_dir)
            path.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(path / "sparkflow.log", encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError:
            root.warning("无法写入 SPARKFLOW_LOG_DIR，仅输出到 stdout")
    return logging.getLogger(name)


def get_logger(name: str = "sparkflow") -> logging.Logger:
    return logging.getLogger(name)
