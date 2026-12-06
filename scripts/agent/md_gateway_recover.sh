#!/usr/bin/env bash
# md_gateway Redis 停机维护后巡检/自动恢复（REDIS-P1）。
#
# 背景：md_gateway 主循环写在 await 上的 Redis 调用可能卡住，进程存活但不再
# 产出行情；代码侧已加心跳异常保护 + 主循环停滞看门狗（停写心跳后 os._exit，
# 由 compose restart: unless-stopped 拉起）。本脚本覆盖看门狗也无法调度的
# 极端场景（事件循环整体阻塞 / 旧代码尚未重启加载）：心跳 key 缺失或容器
# 存活但心跳已过期时，显式重启 md_gateway。
#
# 健康判定复用唯一口径 `{prefix}:proc:md_gateway:hb`（与 /healthz 一致），
# 不引入第二套判定。
#
# 安全：默认 dry-run；仅 --apply 才重启。凭据只从 .devcontainer/.env 读取并以
# 环境变量传入容器（不进命令行/输出）。
#
# owner=ops；长期运维工具（非一次性脚本）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$ROOT/.devcontainer/.env"
PREFIX="${REDIS_KEY_PREFIX:-autotrade}"
GATEWAY_CONTAINER="${MD_GATEWAY_CONTAINER:-devcontainer-md_gateway-1}"
REDIS_CONTAINER="${REDIS_CONTAINER:-devcontainer-redis-1}"
HB_KEY="${PREFIX}:proc:md_gateway:hb"
APPLY=0
WAIT_SECONDS="${MD_GATEWAY_RECOVER_WAIT_SECONDS:-60}"

usage() {
  cat <<'USAGE'
用法: bash scripts/agent/md_gateway_recover.sh [--apply]

默认 dry-run：只检查 md_gateway 心跳并打印建议动作，不做任何写操作。
  --apply   心跳缺失/过期且容器存活时执行 docker restart md_gateway，
            等待心跳恢复（默认最多 60s，可用 MD_GATEWAY_RECOVER_WAIT_SECONDS 调整）。

环境变量（可选）:
  REDIS_KEY_PREFIX                默认 autotrade
  MD_GATEWAY_CONTAINER            默认 devcontainer-md_gateway-1
  REDIS_CONTAINER                 默认 devcontainer-redis-1
退出码: 0=健康/已恢复  2=需要人工/未 apply  3=重启后仍未恢复  4=环境错误
USAGE
}

for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $arg" >&2; usage >&2; exit 4 ;;
  esac
done

command -v docker >/dev/null 2>&1 || { echo "缺少 docker CLI" >&2; exit 4; }

# 只读取 REDIS_PASSWORD，导出为 REDISCLI_AUTH；不打印、不进命令行。
if [ -r "$ENV_FILE" ] && [ -z "${REDISCLI_AUTH:-}" ]; then
  REDISCLI_AUTH="$(sed -n 's/^REDIS_PASSWORD=//p' "$ENV_FILE" | head -1)"
fi
export REDISCLI_AUTH="${REDISCLI_AUTH:-}"

redis_ttl() {
  # 输出秒数：>=0 存在；-2 不存在；-1 无 TTL；非数字=查询失败。
  local out
  if [ -n "${REDISCLI_AUTH:-}" ]; then
    out="$(docker exec -e REDISCLI_AUTH "$REDIS_CONTAINER" \
      redis-cli --no-auth-warning ttl "$HB_KEY" 2>/dev/null || true)"
  else
    out="$(docker exec "$REDIS_CONTAINER" redis-cli ttl "$HB_KEY" 2>/dev/null || true)"
  fi
  printf '%s' "$out"
}

container_running() {
  docker inspect -f '{{.State.Running}}' "$GATEWAY_CONTAINER" 2>/dev/null || echo false
}

ttl="$(redis_ttl)"
running="$(container_running)"

echo "[md_gateway_recover] key=$HB_KEY ttl=${ttl:-<empty>} container_running=$running apply=$APPLY"

if ! [[ "$ttl" =~ ^-?[0-9]+$ ]]; then
  echo "无法读取 Redis 心跳（ttl=${ttl:-<empty>}）：Redis/容器不可达，需人工介入" >&2
  exit 4
fi

if [ "$ttl" -ge 0 ]; then
  echo "心跳存在（剩余 ${ttl}s）：md_gateway 判定健康，无需动作"
  exit 0
fi

if [ "$running" != "true" ]; then
  echo "心跳缺失且容器未运行：compose restart 策略本应拉起；请检查 docker events/日志" >&2
  exit 2
fi

if [ "$APPLY" -ne 1 ]; then
  echo "心跳缺失/过期但容器仍在运行（进程卡死或旧代码）：建议执行 --apply 重启 md_gateway"
  exit 2
fi

echo "执行 docker restart $GATEWAY_CONTAINER ..."
docker restart "$GATEWAY_CONTAINER" >/dev/null

elapsed=0
while [ "$elapsed" -lt "$WAIT_SECONDS" ]; do
  sleep 3
  elapsed=$((elapsed + 3))
  ttl="$(redis_ttl)"
  if [[ "$ttl" =~ ^-?[0-9]+$ ]] && [ "$ttl" -ge 0 ]; then
    echo "重启后心跳恢复（剩余 ${ttl}s，等待 ${elapsed}s）"
    exit 0
  fi
done

echo "重启后 ${WAIT_SECONDS}s 内心跳仍未恢复：需人工检查容器日志" >&2
exit 3
