#!/usr/bin/env bash
# 在装有 Docker 的 Linux 主机（如 CT108 / 飞牛 NAS）上构建并推送镜像到 Docker Hub。
#
#   NAMESPACE=你的dockerhub用户名 VERSION=0.1.0 ./scripts/publish-image.sh
#   NAMESPACE=xxx VERSION=0.1.0 PUSH=0 ./scripts/publish-image.sh   # 只构建不推送
#
# 先 docker login（或用 docker login -u 用户 -p token 走令牌），脚本不保存任何凭据。
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="${VERSION:-0.1.0}"
NAMESPACE="${NAMESPACE:-}"
IMAGE_NAME="${IMAGE_NAME:-sparkkeeper}"
REGISTRY="${REGISTRY:-docker.io}"
PLATFORM="${PLATFORM:-linux/amd64}"
PUSH="${PUSH:-1}"

fail() { echo "[ERROR] $*" >&2; exit 1; }
info() { echo "[INFO] $*"; }

[ -n "$NAMESPACE" ] || fail "请设置 NAMESPACE=你的 Docker Hub 用户名，例如：NAMESPACE=rainbow ./scripts/publish-image.sh"
command -v docker >/dev/null 2>&1 || fail "未找到 docker，请在已安装 Docker 的主机上运行"
docker info >/dev/null 2>&1 || fail "Docker 未运行，或当前用户无权限访问 docker.sock"

if [ "$REGISTRY" = "docker.io" ]; then
  REPO="$NAMESPACE/$IMAGE_NAME"
else
  REPO="$REGISTRY/$NAMESPACE/$IMAGE_NAME"
fi
TAG="$REPO:v$VERSION"

info "构建上下文: $HERE"
info "目标镜像:   $TAG (platform=$PLATFORM)"

docker build --platform "$PLATFORM" \
  -t "$TAG" \
  -t "$REPO:latest" \
  "$HERE"

if [ "$PUSH" = "1" ]; then
  info "推送 $TAG"
  docker push "$TAG"
  info "推送 $REPO:latest"
  docker push "$REPO:latest"
  info "完成。fpk 打包时用：IMAGE=$TAG"
  info "（另一个 tag 也可用：$REPO:latest）"
else
  info "PUSH=0，跳过推送。本地镜像已构建：$TAG"
fi
