#!/usr/bin/env bash
# 清理构建产物：本机 dist 旧 fpk + CT108 历史 dev 镜像 / 构建缓存 / 匿名卷。
#
#   ./scripts/cleanup.sh                 # 只列清单，什么都不删（默认）
#   ./scripts/cleanup.sh --apply        # 真正执行（会再列一次清单并等 5 秒）
#   KEEP=5 ./scripts/cleanup.sh         # 保留最近 5 个 fpk / 5 个 dev 镜像
#
# 安全约定：删除前先列全量清单；--apply 才动手；本机 dist 用「移动到回收区」
# 而不是直接 rm，回收区在 dist/_trash/，可随时手工还原。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE_HOST="${REMOTE_HOST:-docker-server}"
KEEP="${KEEP:-3}"
APPLY=0
[ "${1:-}" = "--apply" ] && APPLY=1

info() { echo "[cleanup] $*"; }
rsh() { ssh -o ConnectTimeout=20 "$REMOTE_HOST" "$@" 2>&1; }

# ---------------------------------------------------------------- 本机 dist
mapfile -t OLD_FPK < <(ls -1t "$ROOT"/dist/*.fpk 2>/dev/null | tail -n +$((KEEP + 1)) || true)
echo "=== 本机 dist 旧包（保留最近 $KEEP 个，以下 ${#OLD_FPK[@]} 个可清理）==="
if [ "${#OLD_FPK[@]}" -eq 0 ]; then echo "  （无）"; else
  du -ch "${OLD_FPK[@]}" | tail -1 | sed 's/^/  合计 /'
  printf '  %s\n' "${OLD_FPK[@]}"
fi

# ---------------------------------------------------------------- CT108 镜像
info "读取 $REMOTE_HOST 上的镜像与缓存占用…"
# 当前 compose 引用的 tag 永不清理（哪怕它序号不是最大）
CURRENT_TAG="$(grep -E '^[[:space:]]*image:' "$ROOT/fpk/app/docker/docker-compose.yaml" \
  | head -1 | sed -E 's/.*image:[[:space:]]*//')"
CURRENT_DEV="$(echo "$CURRENT_TAG" | sed -nE 's/.*-dev([0-9]+).*/\1/p')"
IMAGES="$(rsh "docker images --format '{{.Repository}}:{{.Tag}}' \
  | grep 'sparkkeeper:v0.2.0-dev[0-9]*$'" || true)"
# 按 dev 序号数值降序（不能按字符串排，dev9 > dev53 会排错）；
# 保留序号最大的 KEEP 个，再加上当前在用的那个，其余才是候选。
SORTED="$(echo "$IMAGES" | awk -F'-dev' 'NF==2{print $2"\t"$0}' | sort -k1,1nr | cut -f2- | grep . || true)"
KEEP_DEVS="$(echo "$SORTED" | sed -nE 's/.*-dev([0-9]+)$/\1/p' | sort -nr | uniq | head -n "$KEEP" | paste -sd, -)"
OLD_IMG="$(echo "$SORTED" | awk -v keep="$KEEP_DEVS" -v cur="$CURRENT_DEV" -F'-dev' '
  NF==2 {
    dev=$2
    n=split(keep, ks, ",")
    protected=0
    for (i=1;i<=n;i++) if (ks[i]==dev) protected=1
    if (cur!="" && dev==cur) protected=1
    if (!protected) print $0
  }' | grep . || true)"
echo "=== CT108 sparkkeeper dev 镜像（共 $(echo "$IMAGES" | grep -c . || echo 0) 个）==="
echo "$SORTED" | sed 's/^/  /'
echo "--- 可清理的历史镜像（保留序号最大的 $KEEP 个 + 当前 $CURRENT_TAG）---"
if [ -z "$OLD_IMG" ]; then echo "  （无）"; else echo "$OLD_IMG" | sed 's/^/  /'; fi
echo "=== CT108 构建缓存 / 悬空镜像 / 匿名卷 ==="
rsh "docker system df 2>/dev/null | sed -n '1,6p'; echo '--- dangling ---'; \
     docker images -f dangling=true --format '{{.ID}} {{.Size}}' | head -20" | sed 's/^/  /'

if [ "$APPLY" != "1" ]; then
  echo
  info "这是预览模式，没有删除任何东西。确认无误后加 --apply 执行。"
  exit 0
fi

echo
info "5 秒后开始清理（Ctrl+C 取消）…"
sleep 5

# 本机：移进回收区而不是 rm
if [ "${#OLD_FPK[@]}" -gt 0 ]; then
  TRASH="$ROOT/dist/_trash/$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$TRASH"
  for f in "${OLD_FPK[@]}"; do mv "$f" "$TRASH/"; done
  info "已移动 ${#OLD_FPK[@]} 个旧包到 $TRASH（可手工还原）"
fi

# 远程：删历史 tag（不删 latest / 非 dev tag），再回收构建缓存
if [ -n "$OLD_IMG" ]; then
  # OLD_IMG 里的 tag 以换行分隔，必须压成空格分隔才能安全拼进远程命令
  OLD_IMG_ONELINE="$(echo "$OLD_IMG" | tr '\n' ' ')"
  info "删除历史 dev 镜像…"
  rsh "for t in $OLD_IMG_ONELINE; do docker rmi \"\$t\" >/dev/null 2>&1 && echo removed:\$t || echo skip:\$t; done" | tail -20
fi
info "回收 24h 前的构建缓存与悬空镜像…"
rsh "docker image prune -f --filter 'until=24h' 2>&1 | tail -2; \
     docker builder prune -f --filter 'until=24h' 2>&1 | tail -2" | tail -6
info "清理后占用："
rsh "docker system df 2>/dev/null | sed -n '1,6p'" | sed 's/^/  /'
info "完成"
