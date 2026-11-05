#!/usr/bin/env bash
# 统一日志采集入口：拉指定容器日志，完整内容落盘，只回显尾部/匹配行。
#
# 用法：
#   bash scripts/agent/logs.sh --service trade_gateway --tail 200
#   bash scripts/agent/logs.sh --service api_dashboard --grep 'ERROR|Traceback' --since 10m
#   bash scripts/agent/logs.sh --container devcontainer-trade_gateway-1 --tail all
#
# 服务名即 compose 服务名：app / md_gateway / tq_stream / maintenance /
# strategy_core / backtest_worker / api_dashboard / frontend / trade_gateway / db / redis。
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

SERVICE=""
CONTAINER=""
TAIL=200
GREP=""
SINCE=""
OUT=""

usage() {
  echo "用法: bash scripts/agent/logs.sh (--service <name> | --container <name>) [--tail N|all] [--grep RE] [--since 10m] [--out FILE]" >&2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --service) SERVICE="${2:-}"; shift 2 ;;
    --container) CONTAINER="${2:-}"; shift 2 ;;
    --tail) TAIL="${2:-200}"; shift 2 ;;
    --grep) GREP="${2:-}"; shift 2 ;;
    --since) SINCE="${2:-}"; shift 2 ;;
    --out) OUT="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1" >&2; usage; exit 2 ;;
  esac
done

if [ -z "$CONTAINER" ]; then
  if [ -z "$SERVICE" ]; then
    usage
    exit 2
  fi
  CONTAINER="devcontainer-${SERVICE}-1"
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "docker 不可用：请在 WSL/主机运行本脚本" >&2
  exit 2
fi

LOG="${OUT:-$LOG_DIR/logs-${SERVICE:-$CONTAINER}-$(ts).log}"
mkdir -p "$(dirname "$LOG")"

DOCKER_ARGS=(logs --tail "$TAIL")
if [ -n "$SINCE" ]; then
  DOCKER_ARGS+=(--since "$SINCE")
fi

set +e
docker "${DOCKER_ARGS[@]}" "$CONTAINER" >"$LOG" 2>&1
rc=$?
set -e

status="$(docker inspect -f '{{.State.Status}} since {{.State.StartedAt}}' "$CONTAINER" 2>/dev/null || echo unknown)"
echo "=== ${CONTAINER} (${status}) ==="

if [ -n "$GREP" ]; then
  echo "--- 匹配 '${GREP}'（最多 ${TAIL_LINES} 行）---"
  grep -E "$GREP" "$LOG" 2>/dev/null | tail -n "$TAIL_LINES" || true
else
  echo "--- 最后 ${TAIL_LINES} 行 ---"
  tail -n "$TAIL_LINES" "$LOG" 2>/dev/null || true
fi

echo "--- 完整日志：${LOG}（exit=${rc}）---"
exit "$rc"
