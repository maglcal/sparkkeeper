#!/bin/sh
set -eu
# 一次性任务入口；由外部 cron / 飞牛计划任务调用
cd "$(dirname "$0")/.."
exec python main.py --doTask
