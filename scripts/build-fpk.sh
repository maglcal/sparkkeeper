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

# --- 版本：只在显式传入时改 manifest ---
if [ -n "$VERSION" ]; then
  sed -i "s/^version *=.*/version               = ${VERSION}/" "$MANIFEST"
fi
echo "manifest version：$(grep -E '^version' "$MANIFEST" | sed -E 's/.*=[[:space:]]*//')"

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
