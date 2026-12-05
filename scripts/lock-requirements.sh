#!/bin/sh
# 重新生成 requirements.lock（全量传递依赖 + sha256）。
#
# 为什么必须在 python:3.11-slim 里跑：锁文件要跟镜像里的解释器一致，3.13 上解析出的
# 依赖集合与 3.11 可能不同（条件依赖、轮子可用性），在别的版本上生成的锁装不进镜像。
#
# 用法（在装有 Docker 的主机）：
#   sh scripts/lock-requirements.sh
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
docker run --rm -v "$ROOT:/w" -w /w python:3.11-slim sh -c '
  pip install --quiet --disable-pip-version-check pip-tools==7.4.1 \
  && pip-compile --quiet --generate-hashes --strip-extras \
       --output-file requirements.lock requirements.in
'
echo "已生成 $ROOT/requirements.lock"
