#!/usr/bin/env bash
# 一键出包：本机（Windows Git Bash）跑，远程构建机 负责 build / push / fnpack 签名。
#
#   VERSION=0.2.0-36 DEV=54 ./scripts/release.sh
#   VERSION=0.2.0-36 DEV=54 SKIP_TESTS=1 ./scripts/release.sh   # 已跑过测试时
#   VERSION=0.2.0-36 DEV=54 STEP=build ./scripts/release.sh     # 源码已同步，从构建开始
#   VERSION=0.2.0-36 DEV=54 STEP=pack ./scripts/release.sh      # 只重打包 + 取回
# STEP 是「起点」，选中的步骤及其后所有步骤都会执行。
#
# 为什么要绕 nohup + *.done：
#   构建机的 ssh 在 docker build / push 期间会被重置（长连接必断），但远程进程
#   不会因此终止。所以每个耗时步骤都在远程后台起，写 xxx.done 记录退出码，
#   本机用短连接轮询，断了重连即可，绝不把长时间任务挂在 ssh 会话里。
#
# 前置：ssh 别名 docker-server 已配好；构建机上有 fnpack 且已导入有效证书；
#       已 docker login 到 ACR；本地已装 pytest（PYTHONPATH=app）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE_HOST="${REMOTE_HOST:-docker-server}"
REMOTE_DIR="${REMOTE_DIR:-/tmp/spk}"
VERSION="${VERSION:-}"
DEV="${DEV:-}"
STEP="${STEP:-all}"          # all | build | push | pack
SKIP_TESTS="${SKIP_TESTS:-0}"
KEEP="${KEEP:-3}"            # 取回后 dist 保留最近几个包（其余只列清单，不删）

info() { echo "[release] $*"; }
fail() { echo "[ERROR] $*" >&2; exit 1; }

[ -n "$VERSION" ] || fail "请传 VERSION=0.2.0-36"
[ -n "$DEV" ] || fail "请传 DEV=54（镜像 tag v0.2.0-dev54 的序号）"

# STEP 是起点序号：1=版本/测试/同步，2=构建，3=推送，4=打包，5=取回。
# 选中后一直跑到最后，方便 ssh 断掉后从中断处续跑而不重复前面的步骤。
case "$STEP" in
  all)   FROM=1 ;;
  build) FROM=2 ;;
  push)  FROM=3 ;;
  pack)  FROM=4 ;;
  *) fail "STEP 只能是 all / build / push / pack" ;;
esac

MANIFEST="$ROOT/fpk/manifest"
COMPOSE="$ROOT/fpk/app/docker/docker-compose.yaml"
# 镜像 tag：分支测试版（X.Y.Z-N 数字后缀）→ vX.Y.Z-devN——主段取自 VERSION，
# DEV 与版本后缀同步递增（打包标准 2026-12-07 定：0.1.0-1 配 dev1，一一对应好对账）；
# 正式版（纯三段 X.Y.Z）加时间戳后缀 v0.1.1-bYYYYMMDDHHMMSS。
# 为什么必须唯一：compose 默认 pull_policy=missing，本地已有该 tag 就不拉——
# 2026-12-07 实锤事故：同 tag 反复出包，NAS 升级后一直跑旧镜像，
# "登录换入口"等修复全没生效。tag 变了，升级时 compose 才会拉新镜像。
# fnpack 只收 x.y.z[-r]（manifest version），镜像 tag 不受此限制。
if [[ "$VERSION" =~ ^([0-9]+\.[0-9]+\.[0-9]+)-([0-9]+)$ ]]; then
  # 打包标准（2026-12-07）：DEV 与版本后缀同步递增，传错直接拦下，
  # 免得出现 0.1.0-12 配 dev7 这种对不上账的包
  [ "$DEV" = "${BASH_REMATCH[2]}" ] || fail "打包标准：DEV 必须与版本后缀一致（VERSION=$VERSION → DEV=${BASH_REMATCH[2]}）"
  NEW_TAG="v${BASH_REMATCH[1]}-dev${DEV}"
else
  NEW_TAG="v${VERSION}-b$(date +%Y%m%d%H%M%S)"
fi

# 远程短连接（构建机会 reset，命令要幂等、输出要短）
rsh() { ssh -o ConnectTimeout=20 -o ServerAliveInterval=15 "$REMOTE_HOST" "$@" 2>&1; }

# 轮询远程后台任务：读 *.done 的退出码，顺带把日志尾部带回来
wait_done() {
  local name="$1" limit="${2:-1200}" waited=0 code probe
  while [ "$waited" -lt "$limit" ]; do
    # ssh 随时可能 reset：把读取包在容错里，读到纯数字才算完成
    probe="$(rsh "test -f $REMOTE_DIR/$name.done && cat $REMOTE_DIR/$name.done" 2>/dev/null || true)"
    if echo "$probe" | grep -qE '^[0-9]+$'; then
      code="$(echo "$probe" | grep -E '^[0-9]+$' | tail -1)"
      info "--- $name 日志尾部 ---"
      rsh "tail -12 $REMOTE_DIR/$name.log" 2>/dev/null | tail -12 || true
      [ "$code" = "0" ] || fail "$name 失败（exit=$code）"
      return 0
    fi
    sleep 5
    waited=$((waited + 5))
    if [ $((waited % 60)) -eq 0 ]; then info "$name 仍在跑（${waited}s）…"; fi
  done
  fail "$name 超时（${limit}s），可 ssh $REMOTE_HOST 查 $REMOTE_DIR/$name.log"
}

remote_bg() {
  # remote_bg <name> <command>
  # 构建机在发命令这条 ssh 上也可能 reset；nohup 进程往往已经起来了。
  # 所以发命令失败不退出，改由后续 wait_done 轮询 *.done 判断是否真的没起来。
  local name="$1" cmd="$2" running
  # 若上一次运行已触发同名任务且仍在跑（有 log、无 done、日志 5 分钟内更新过），
  # 就别重复起一个，直接交给 wait_done 等它结束——这也是 STEP=build 续跑的关键。
  running="$(rsh "if [ -f $REMOTE_DIR/$name.log ] && [ ! -f $REMOTE_DIR/$name.done ] \
      && [ -n \"\$(find $REMOTE_DIR/$name.log -mmin -5 2>/dev/null)\" ]; then echo RUNNING; fi" \
      2>/dev/null || true)"
  if echo "$running" | grep -q RUNNING; then
    info "检测到 $name 已在远程运行，跳过重复触发，直接等待"
    return 0
  fi
  rsh "cd $REMOTE_DIR && rm -f $name.log $name.done \
    && nohup sh -c '$cmd > $name.log 2>&1; echo \$? > $name.done' >/dev/null 2>&1 & echo started" \
    | tail -1 || true
  # 给后台进程一点落盘时间，避免 wait_done 第一次轮询时日志还没建
  sleep 2
  info "已触发 $name（若 ssh 断连，进程仍在远程运行）"
}

# ---------------------------------------------------------------- 1. 版本与检查
if [ "$FROM" -le 1 ]; then
  python - "$VERSION" "$DEV" "$ROOT" "$NEW_TAG" <<'PY'
import os, pathlib, re, sys
version, dev, root, tag = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3]), sys.argv[4]
(pathlib.Path(root) / "app/VERSION").write_bytes((version + "\n").encode())
m = pathlib.Path(root) / "fpk/manifest"
s = m.read_text(encoding="utf-8")
m.write_text(re.sub(r"^version\s*=.*$", f"version               = {version}", s, count=1, flags=re.M), encoding="utf-8", newline="\n")
# 打包标准：每包同步 manifest changelog 为本次更新的单条摘要（打包标准 2026-12-07）
cl = os.environ.get("CHANGELOG_TEXT", "").strip()
if cl:
    # 护栏：CHANGELOG_TEXT 若以 / 开头（如 "/chat 直达页…"），Git Bash(MSYS) 会把
    # 它当 POSIX 路径自动转成盘符路径写进 manifest（2026-12-17 包十事故）。
    # 中招特征：出现盘符 + PortableGit。宁可 fail 也不带病出包。
    if re.match(r"^[A-Za-z]:[/\\]", cl) or "PortableGit" in cl:
        sys.exit(f"[ERROR] CHANGELOG_TEXT 疑似被 MSYS 路径转换污染：{cl[:80]!r}\n"
                 f"        文案请勿以 / 开头（会被当路径转换），改写为中文开头再出包。")
    cl = " ".join(cl.split())  # manifest changelog 是单行，压掉换行
    s = m.read_text(encoding="utf-8")
    m.write_text(re.sub(r"^changelog\s*=.*$", f"changelog             = {cl}", s, count=1, flags=re.M), encoding="utf-8", newline="\n")
c = pathlib.Path(root) / "fpk/app/docker/docker-compose.yaml"
t = c.read_text(encoding="utf-8")
t = re.sub(r"(image:\s*[^\s:]+:)\S+", rf"\g<1>{tag}", t)
c.write_text(t, encoding="utf-8", newline="\n")
print(f"version/manifest/compose 已更新（镜像 tag {tag}，changelog {'已同步' if cl else '未传 CHANGELOG_TEXT 保持原样'}）")
PY
fi

# TAG 以 compose 为准：step 1 写进去的是本次构建的 tag；续跑（FROM>1）时
# 沿用上次写入的 tag，保证 build/push/pack 三步永远指向同一个镜像。
TAG="$(grep -E '^[[:space:]]*image:' "$COMPOSE" | head -1 | sed -E 's/.*image:[[:space:]]*//')"
[ -n "$TAG" ] || fail "无法从 compose 解析镜像 tag"
info "目标版本 $VERSION / 镜像 $TAG"

if [ "$SKIP_TESTS" != "1" ] && [ "$FROM" -le 1 ]; then
  info "本地全量测试"
  (cd "$ROOT" && PYTHONPATH=app python -m pytest tests/ -q 2>&1 | tail -4) || fail "测试未通过"
fi

# ---------------------------------------------------------------- 2. 同步源码
# 注意：绝不能加 --exclude='*.png'！0.2.0-35 桌面图标空白就是这么来的：
# fpk/app/ui/images/icon_64.png / icon_256.png 被排除，Linux 下大写的
# ICON.PNG 幸存，于是应用中心有图标、桌面格子空白。验证截图都在项目外，
# 项目内的 png 全是必须随包分发的图标。
if [ "$FROM" -le 1 ]; then
  info "同步源码到 $REMOTE_HOST:$REMOTE_DIR"
  # tar | ssh 在 reset 时 pipefail 会误报，但远端通常已收完并解开；
  # 用一次短连接复核 VERSION 与图标，确认同步真的成功才算过关。
  (cd "$ROOT" && tar czf - \
      --exclude=./node_modules --exclude=./dist --exclude=./data --exclude=./tmp \
      --exclude=./tests --exclude=./.venv --exclude=./.git --exclude=./.pytest_cache \
      --exclude=__pycache__ --exclude='*.pyc' .) \
    | rsh "rm -rf $REMOTE_DIR && mkdir -p $REMOTE_DIR && tar xzf - -C $REMOTE_DIR \
           && rm -rf $REMOTE_DIR/.venv $REMOTE_DIR/.git $REMOTE_DIR/.pytest_cache \
           && echo SYNC_OK" || true
  CHECK="$(rsh "test \"\$(cat $REMOTE_DIR/app/VERSION 2>/dev/null)\" = '$VERSION' \
             && test -s $REMOTE_DIR/fpk/app/ui/images/icon_64.png \
             && test -s $REMOTE_DIR/fpk/app/ui/images/icon_256.png \
             && test -s $REMOTE_DIR/requirements.lock \
             && echo VERIFY_OK" 2>/dev/null || true)"
  echo "$CHECK" | grep -q VERIFY_OK \
    || fail "同步校验失败（VERSION / 图标 / lock 有缺失），请检查 $REMOTE_HOST:$REMOTE_DIR"
  info "同步校验通过：VERSION + 两个桌面图标 + requirements.lock 齐全"
fi

# ---------------------------------------------------------------- 3. 构建镜像
if [ "$FROM" -le 2 ]; then
  info "后台构建镜像（ACR 必须关 provenance/sbom）"
  remote_bg build "docker build --provenance=false --sbom=false --platform linux/amd64 -t $TAG $REMOTE_DIR"
  wait_done build 1200
  info "校验镜像内版本与依赖"
  rsh "docker run --rm --entrypoint sh $TAG -c 'cat /app/VERSION; grep -q SPARKFLOW_GATEWAY_MODE /app/webui/app.py && echo AUTH_GATEWAY_OK; python -c \"import fastapi,pydantic,playwright,uvicorn;print(fastapi.__version__,pydantic.VERSION,uvicorn.__version__)\"'" | tail -4
fi

# ---------------------------------------------------------------- 4. 推送镜像
if [ "$FROM" -le 3 ]; then
  info "后台推送镜像"
  remote_bg push "docker push $TAG"
  wait_done push 900
fi

# ---------------------------------------------------------------- 5. fnpack 签名打包
if [ "$FROM" -le 4 ]; then
  info "后台打包 fpk（签名证书在构建机上）"
  rsh "cd $REMOTE_DIR && ~/fnpack cert status 2>&1 | head -6" | head -6 || true
  remote_bg pack "PATH=\$HOME:\$PATH TMPDIR=\$HOME/tmp ./scripts/build-fpk.sh"
  wait_done pack 600
fi

# ---------------------------------------------------------------- 6. 取回与核对
if [ "$FROM" -le 5 ]; then
  OUT="$ROOT/dist/sparkkeeper-v${VERSION}.fpk"
  info "取回产物 -> $OUT"
  mkdir -p "$ROOT/dist"
  scp -o ConnectTimeout=30 "$REMOTE_HOST:$REMOTE_DIR/fpk/sparkkeeper.fpk" "$OUT" >/dev/null
  sha256sum "$OUT"
  rm -rf /tmp/spk-verify && mkdir -p /tmp/spk-verify
  tar xzf "$OUT" -C /tmp/spk-verify
  echo "manifest: $(grep -m1 '^version' /tmp/spk-verify/manifest)"
  echo "图标清单: $(tar -xzOf "$OUT" app.tgz | tar -tzf - | grep 'ui/images/' | tr '\n' ' ')"
  echo "镜像:     $(tar -xzOf "$OUT" app.tgz | tar -xzOf - docker/docker-compose.yaml | grep 'image:' | head -1)"
  echo "签名:     $(tar -xzOf "$OUT" META-INF/developer.crt | openssl x509 -noout -serial -fingerprint -sha256 2>/dev/null | tr '\n' ' ')"
  echo
  info "旧包清单（只列不删）："
  ls -1t "$ROOT"/dist/*.fpk | tail -n +$((KEEP + 1)) | sed 's/^/  /'
  info "完成：$OUT"
fi
