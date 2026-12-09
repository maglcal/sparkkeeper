#!/bin/sh
# 单容器同时启动调度器与 Web 控制台；fpk 容器形态用。
# 任一主进程退出则容器退出，由飞牛 appcenter / restart 策略拉起。
set -u
cd /app
# 以脚本方式启动时 sys.path[0] 是 /app/scripts，需显式把 /app 加进模块搜索路径
PYTHONPATH="/app${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONPATH

# 启动诊断：出权限问题时，日志里要能一眼看到容器实际身份与数据目录属主。
PROFILE_ROOT="${SPARKFLOW_PROFILE_ROOT:-/app/var/douyin}"
echo "[serve_all] uid=$(id -u):$(id -g) profile_root=$PROFILE_ROOT"
ls -ldn "$PROFILE_ROOT" 2>/dev/null || echo "[serve_all] profile_root 不存在，稍后创建"

# 抖音私信必须"有头"浏览器：无头模式下安全 SDK 会识别环境，二维码不下发。
# 容器里没有物理显示，先用 Xvfb 开一块虚拟屏。
# 判定不能只看 DISPLAY，也不能只看 socket 文件：docker restart 会保留可写层，
# 上一轮 Xvfb 已经被杀，但 /tmp/.X11-unix/X99 这个 socket 文件还留着。
# 所以按锁文件里的 PID 判断进程是否真的活着（Xvfb 会写 /tmp/.X<n>-lock）。
# 注意：非 root 下 Xvfb 自己建不出 /tmp/.X11-unix（报 euid != 0），必须先建好。
XVFB_PID=""
HAVE_X=""
XNUM=""
if [ -n "${DISPLAY:-}" ]; then
  XNUM="${DISPLAY#:}"
  if [ -f "/tmp/.X${XNUM}-lock" ] && kill -0 "$(cat "/tmp/.X${XNUM}-lock" 2>/dev/null)" 2>/dev/null; then
    HAVE_X=1
  else
    # 僵尸残留：socket / 锁文件都在但进程死了，清掉再起，否则 Xvfb 会拒绝启动
    rm -f "/tmp/.X${XNUM}-lock" "/tmp/.X11-unix/X${XNUM}" 2>/dev/null || true
  fi
fi
if [ -z "$HAVE_X" ] && command -v Xvfb >/dev/null 2>&1; then
  mkdir -p /tmp/.X11-unix 2>/dev/null && chmod 1777 /tmp/.X11-unix 2>/dev/null || true
  export DISPLAY=:99
  # 屏幕要比浏览器内容区（1280x800）大：屏幕不够大时 Chromium 会把页面
  # 缩放到可用区域，Playwright 的点击坐标随之偏移，点了没反应。
  Xvfb :99 -screen 0 1600x1000x24 -nolisten tcp >/dev/null 2>&1 &
  XVFB_PID=$!
  sleep 1
  echo "[serve_all] Xvfb 已启动 DISPLAY=$DISPLAY pid=$XVFB_PID"
else
  echo "[serve_all] 使用现有 DISPLAY=${DISPLAY:-（无）}"
fi

# 首次启动：把示例配置复制到挂载的 etc 目录，之后用户修改不会被覆盖。
# SPARKFLOW_CONFIG_DIR 由 compose 指向飞牛托管的 etc 共享目录。
# 老版本装过之后 etc 里会留下旧结构配置（demo 账号 / worker=noop / 时间窗），
# 只补文件不够，还要做一次结构迁移，否则页面显示「配置里没有抖音账号」。
CFG_DIR="${SPARKFLOW_CONFIG_DIR:-/app/etc}"
mkdir -p "$CFG_DIR"
export SPARKFLOW_CONFIG_FILE="$CFG_DIR/config.json"
python scripts/ensure_config.py || echo "[serve_all] 配置校正失败，沿用现有配置"

python scripts/cron_runner.py --loop &
SCHED_PID=$!
# 网关模式只监听 Unix Socket：这里连 host/port 都不传，免得哪天环境变量丢了
# 又退回 0.0.0.0:8787 这种公网可直连的形态（审核就是这么被拒的）。
if [ "${SPARKFLOW_GATEWAY_MODE:-}" = "1" ]; then
  python main.py --web &
else
  python main.py --web --host "${SPARKFLOW_BIND_ADDRESS:-0.0.0.0}" --port "${SPARKFLOW_UI_PORT:-8787}" &
fi
WEB_PID=$!

cleanup() {
  kill "$SCHED_PID" "$WEB_PID" 2>/dev/null || true
  [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null
  wait "$SCHED_PID" 2>/dev/null || true
  wait "$WEB_PID" 2>/dev/null || true
  true
}
trap cleanup INT TERM

# 两个进程都必须活着：定时器异常退出时 Web 仍正常，旧逻辑会让容器一直不重启，
# 表现就是「页面能打开、定时任务却再也没触发」。这里发现任一进程退出就结束容器，
# 交给 compose 的 restart: unless-stopped 拉起。
STATUS=0
while kill -0 "$SCHED_PID" 2>/dev/null && kill -0 "$WEB_PID" 2>/dev/null; do
  sleep 5
done
if ! kill -0 "$WEB_PID" 2>/dev/null; then
  wait "$WEB_PID"
  STATUS=$?
else
  echo "[serve_all] 定时器进程已退出，准备重启容器" >&2
  STATUS=1
fi
cleanup
exit "$STATUS"
