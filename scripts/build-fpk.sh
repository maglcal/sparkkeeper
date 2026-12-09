#!/usr/bin/env bash
# 构建飞牛 Docker 类型 fpk。
#
# 前置：
#   1) 镜像已推送到公开仓库（飞牛不现场 build）：
#        docker build --platform linux/amd64 -t <image> . && docker push <image>
#   2) 在 Linux / 飞牛设备上运行本脚本（Windows 版 fnpack 1.3.3 打包已知失败）
#   3) 上架需签名：先 fnpack cert import -key developer.key -crt developer.crt
#
# 用法：
#   ./scripts/build-fpk.sh                                  # 用 compose 里写死的镜像，签名打包
#   IMAGE=other/name:v0.1.1 ./scripts/build-fpk.sh          # 覆盖镜像地址
#   SIGN=0 ./scripts/build-fpk.sh                           # 无签名调试包（不可上架）
#   VERSION=0.1.1 ./scripts/build-fpk.sh                    # 覆盖 manifest version
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FPK_DIR="$ROOT/fpk"
COMPOSE="$FPK_DIR/app/docker/docker-compose.yaml"
MANIFEST="$FPK_DIR/manifest"
IMAGE="${IMAGE:-}"
VERSION="${VERSION:-}"
FNPACK="${FNPACK:-fnpack}"
SIGN="${SIGN:-1}"

command -v "$FNPACK" >/dev/null 2>&1 || { echo "ERROR: 找不到 fnpack（可用 FNPACK=/path/to/fnpack 指定）" >&2; exit 1; }

# --- 桌面图标必须有（0.2.0-35 事故）---
# ui/config 声明 "icon": "images/icon_{0}.png"，飞牛桌面格子读的是
# app/ui/images/icon_64.png / icon_256.png，不是根目录的 ICON.PNG。
# 曾有同步命令用 --exclude='*.png' 把小写图标排除，结果应用中心有图标、
# 桌面格子空白；这里在打包前直接卡住，绝不出这种坏包。
for _pair in "ICON.PNG:icon_64.png:64" "ICON_256.PNG:icon_256.png:256"; do
  _root="${_pair%%:*}"; _rest="${_pair#*:}"; _ui="${_rest%%:*}"; _size="${_rest##*:}"
  _f="$FPK_DIR/app/ui/images/$_ui"
  [ -s "$_f" ] || { echo "ERROR: 缺少桌面图标 $_f（检查同步命令是否排除了 *.png）" >&2; exit 1; }
  cmp -s "$FPK_DIR/$_root" "$_f" \
    || { echo "ERROR: $_ui 与 $_root 不一致，桌面与应用中心会显示不同图标" >&2; exit 1; }
  _w="$(od -An -tu1 -j16 -N4 "$_f" | awk '{print $1*16777216+$2*65536+$3*256+$4}')"
  [ "$_w" = "$_size" ] || { echo "ERROR: $_ui 宽度应为 ${_size}px，实际 ${_w}px" >&2; exit 1; }
done
echo "桌面图标校验：icon_64.png / icon_256.png 就位且与根图标一致"

# --- 镜像引用：占位符形态则注入，写死形态则校验/覆盖 ---
if grep -q '__IMAGE__' "$COMPOSE"; then
  [ -z "$IMAGE" ] && { echo "ERROR: compose 用占位符 __IMAGE__，必须通过 IMAGE 指定镜像" >&2; exit 1; }
  sed -i "s#image: __IMAGE__#image: ${IMAGE}#" "$COMPOSE"
  RESTORE_PLACEHOLDER=1
else
  CURRENT="$(grep -E '^[[:space:]]*image:[[:space:]]*' "$COMPOSE" | head -1 | sed -E 's/.*image:[[:space:]]*//')"
  if [ -n "$IMAGE" ] && [ "$IMAGE" != "$CURRENT" ]; then
    echo "注意：compose 镜像 ${CURRENT} -> ${IMAGE}"
    sed -i "s#image: ${CURRENT}#image: ${IMAGE}#" "$COMPOSE"
  fi
  RESTORE_PLACEHOLDER=0
  echo "镜像引用：$(grep -E '^[[:space:]]*image:[[:space:]]*' "$COMPOSE" | head -1 | sed -E 's/.*image:[[:space:]]*//')"
fi

# --- 安全接线：审核硬要求，禁止回退到公网 TCP + 私网即信任 ---
if grep -qE '^[[:space:]]*ports[[:space:]]*:' "$COMPOSE"; then
  echo "ERROR: 不允许发布 TCP 端口；飞牛包必须只通过统一网关 Unix Socket 访问" >&2
  exit 1
fi
grep -q 'SPARKFLOW_GATEWAY_MODE: "1"' "$COMPOSE" || { echo "ERROR: 缺少网关模式" >&2; exit 1; }
grep -q 'gatewaySocket' "$FPK_DIR/app/ui/config" || { echo "ERROR: 桌面入口未接入统一网关" >&2; exit 1; }
echo "安全接线校验：无 TCP 端口，统一网关与管理员入口已配置"

# --- 版本：只在显式传入时改 manifest ---
if [ -n "$VERSION" ]; then
  sed -i "s/^version *=.*/version               = ${VERSION}/" "$MANIFEST"
fi
echo "manifest version：$(grep -E '^version' "$MANIFEST" | sed -E 's/.*=[[:space:]]*//')"

# --- 行尾归一：脚本必须 LF，CRLF 进 Linux 会直接语法错误 ---
# 背景：Windows 编辑器保存的 cmd 脚本带 \r，飞牛上执行时首行就是
#   "/var/apps/x/target/cmd/uninstall_init: $'\r': command not found"
# 然后 case ... in 处语法错误退出，脚本等于从未运行（0.2.0-27 卸载删不掉数据的原因之一）。
# 只处理明确的文本文件，绝不碰图标等二进制。
for _f in "$FPK_DIR"/cmd/* "$FPK_DIR"/wizard/* "$FPK_DIR/manifest" \
          "$FPK_DIR"/app/docker/docker-compose.yaml "$FPK_DIR"/app/ui/config; do
  [ -f "$_f" ] || continue
  if grep -qU $'\r' "$_f" 2>/dev/null; then
    echo "行尾归一（CRLF→LF）：${_f#"$FPK_DIR"/}"
    sed -i 's/\r$//' "$_f"
  fi
done
# 生命周期脚本必须可执行，且不能带 BOM
if [ -d "$FPK_DIR/cmd" ]; then
  chmod 0755 "$FPK_DIR"/cmd/*
  for _f in "$FPK_DIR"/cmd/*; do
    [ -f "$_f" ] || continue
    if [ "$(head -c3 "$_f" | od -An -tx1 | tr -d ' \n')" = "efbbbf" ]; then
      echo "警告：${_f#"$FPK_DIR"/} 带 UTF-8 BOM，可能导致 shebang 失效" >&2
    fi
  done
fi

# --- 打包 ---
# TMPDIR 必须指到项目外，否则 1.3.3 会把自己的临时产物递归打包进去
export TMPDIR="${TMPDIR:-$HOME/tmp}"
mkdir -p "$TMPDIR"

cd "$FPK_DIR"
rm -f ./*.fpk
if [ "$SIGN" = "1" ]; then
  "$FNPACK" build
else
  echo "警告：--nosign 生成的包仅可本地调试，不能上架分发" >&2
  "$FNPACK" build --nosign
fi

FPK_FILE="$(ls -1 ./*.fpk 2>/dev/null | head -1 || true)"
[ -z "$FPK_FILE" ] && { echo "ERROR: 未找到产物" >&2; exit 1; }

# --- 产物内复查：app.tgz 里必须真的带着桌面图标 ---
# fnpack 有自己的打包规则，前面源文件齐全不代表产物里也有（-35 就是这么漏的）。
_APP_TGZ="$(tar -xzOf "$FPK_FILE" app.tgz 2>/dev/null | tar -tzf - 2>/dev/null || true)"
for _ui in icon_64.png icon_256.png; do
  echo "$_APP_TGZ" | grep -qx "ui/images/$_ui" \
    || { echo "ERROR: 产物 app.tgz 缺少 ui/images/$_ui" >&2; exit 1; }
done
echo "产物复查：app.tgz 内 ui/images 图标齐全"

echo
echo "产物：$FPK_FILE"
echo "大小：$(du -h "$FPK_FILE" | cut -f1)"
echo "SHA256：$(sha256sum "$FPK_FILE" | cut -d' ' -f1)"
if [ "$SIGN" = "1" ]; then
  echo "签名证书：$(tar -xzOf "$FPK_FILE" META-INF/developer.crt 2>/dev/null \
    | openssl x509 -noout -subject -fingerprint -sha256 2>/dev/null | tr '\n' ' ' || echo '读取失败')"
fi

# --- 还原占位符（仅占位符形态）---
if [ "$RESTORE_PLACEHOLDER" = "1" ]; then
  sed -i "s#image: ${IMAGE}#image: __IMAGE__#" "$COMPOSE"
  echo "已还原 compose 占位符"
fi
