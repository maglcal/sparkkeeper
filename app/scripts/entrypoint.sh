#!/bin/sh
# 容器入口：先以 root 对齐挂载目录属主，再降权到应用用户运行。
#
# 为什么需要这一步：飞牛把持久化目录（shares/sparkkeeper/data、etc 和 target）
# 以 root 身份建在宿主上，而应用按 TRIM_UID 以普通用户运行。目录存在但写不进去，
# 代码里的 mkdir(exist_ok=True) 不会报错，直到 os.open 写锁文件才抛 EACCES，
# 表现就是「火花抓取失败：PermissionError ... .browser.lock」。
#
# 这里只在启动瞬间持有 root，对齐完属主立刻 setpriv 降权，长期仍是最小权限。
# 独立 Docker 部署（镜像默认 USER sparkflow）不以 root 启动，会直接放行，行为不变。
set -u

RUN_UID="${TRIM_UID:-1000}"
RUN_GID="${TRIM_GID:-1000}"
case "$RUN_UID" in '' | *[!0-9]*) RUN_UID=1000 ;; esac
case "$RUN_GID" in '' | *[!0-9]*) RUN_GID=1000 ;; esac

if [ "$(id -u)" != "0" ]; then
  exec "$@"
fi

# Xvfb 在非 root 下建不出 /tmp/.X11-unix，趁 root 先把目录备好。
mkdir -p /tmp/.X11-unix 2>/dev/null || true
chmod 1777 /tmp/.X11-unix 2>/dev/null || true
# Chromium 需要可写 HOME；固定放在持久卷里，避免每次重建丢缓存。
mkdir -p /app/var/home 2>/dev/null || true

DATA_DIRS="/app/etc /app/var /app/logs /app/data /var/apps/sparkkeeper/target"
for d in $DATA_DIRS; do
  [ -d "$d" ] || continue
  owner="$(stat -c '%u:%g' "$d" 2>/dev/null || echo unknown)"
  if [ "$owner" != "$RUN_UID:$RUN_GID" ]; then
    # 顶层属主不对，整棵树一起改
    chown -R "$RUN_UID:$RUN_GID" "$d" 2>/dev/null \
      || echo "[entrypoint] 修正属主失败: $d" >&2
    echo "[entrypoint] 已修正属主 $d ($owner -> $RUN_UID:$RUN_GID)"
  else
    # 顶层对不代表树内对：旧版本以别的 uid 跑过、或手工动过目录，都会留下
    # 属主不一致的单个文件（例如 600 的 .browser.lock），只查顶层会漏掉它们。
    # find 只对不一致的条目动手，比每次 chown -R 全树省事。
    fixed="$(find "$d" \( \! -user "$RUN_UID" -o \! -group "$RUN_GID" \) \
      -exec chown -h "$RUN_UID:$RUN_GID" {} + -print 2>/dev/null | wc -l)"
    if [ "${fixed:-0}" -gt 0 ]; then
      echo "[entrypoint] 修正 $d 内 $fixed 个属主异常项"
    fi
  fi
done
chown "$RUN_UID:$RUN_GID" /app/var/home 2>/dev/null || true

export HOME="${HOME_OVERRIDE:-/app/var/home}"
export XDG_CACHE_HOME="$HOME/.cache"

echo "[entrypoint] 降权运行 uid=$RUN_UID gid=$RUN_GID"

if command -v setpriv >/dev/null 2>&1; then
  exec setpriv --reuid="$RUN_UID" --regid="$RUN_GID" --clear-groups "$@"
fi

# 兜底：没有 setpriv 时用 su 切换（镜像内 uid 1000 对应 sparkflow）。
if [ "$RUN_UID" = "1000" ] && command -v su >/dev/null 2>&1; then
  exec su sparkflow -s /bin/sh -c "$(printf '%s ' "$@")"
fi

# 两个都不行就别以 root 跑浏览器（root 下 Chromium 必须关沙箱，等于自废防护）。
echo "[entrypoint] 缺少降权工具，拒绝以 root 启动" >&2
exit 1
