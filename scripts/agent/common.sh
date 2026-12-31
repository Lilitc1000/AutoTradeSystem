#!/usr/bin/env bash
# agent 脚本公共函数：定位仓库根、日志目录、执行环境与输出截断。
# 被 test.sh / logs.sh / evidence.sh source，不单独执行。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LOG_DIR="${ATS_AGENT_LOG_DIR:-/tmp/ats-agent}"
TAIL_LINES="${ATS_AGENT_TAIL:-80}"
mkdir -p "$LOG_DIR"

ts() { date +%Y%m%d-%H%M%S; }

# 容器内 sshd 会话不继承 compose 注入的环境变量：从 .devcontainer/.env 按 compose 同一套
# 公式构造。不构造的后果是连库/连 Redis 用例**静默 skip**（r0f 会少跑 1229 条连库用例，
# 看起来"全绿"其实只跑了一半）。只在对应变量未设置时生效，且不打印任何值。
load_devcontainer_env() {
  local env_file="$ROOT/.devcontainer/.env"
  [ -r "$env_file" ] || return 0
  local pg_user pg_db pg_pwd redis_pwd
  pg_user="$(sed -n 's/^POSTGRES_USER=//p' "$env_file" | head -1)"
  pg_db="$(sed -n 's/^POSTGRES_DB=//p' "$env_file" | head -1)"
  pg_pwd="$(sed -n 's/^POSTGRES_PASSWORD=//p' "$env_file" | head -1)"
  redis_pwd="$(sed -n 's/^REDIS_PASSWORD=//p' "$env_file" | head -1)"
  if [ -z "${ATS_TEST_DATABASE_URL:-}" ] && [ -n "$pg_pwd" ]; then
    export ATS_TEST_DATABASE_URL="postgresql+asyncpg://${pg_user:-autotrade}:${pg_pwd}@db:5432/${pg_db:-autotrade}_test"
  fi
  if [ -z "${REDIS_URL:-}" ] && [ -n "$redis_pwd" ]; then
    export REDIS_URL="redis://:${redis_pwd}@redis:6379"
    export REDIS_PASSWORD="$redis_pwd"
  fi
  return 0
}

if [ -f /.dockerenv ]; then load_devcontainer_env || true; fi

# 执行环境自动检测：
#   container = 已经在 app 容器内（/workspace 挂载仓库）
#   docker    = 主机有 docker CLI 且 app 容器在运行
#   ats       = Windows/WSL 主机，走 scripts/dev/ats.py SSH 通道
#   local     = 直接在当前主机执行（要求依赖已安装）
detect_mode() {
  if [ -f /.dockerenv ] && [ -d /workspace/backend ]; then
    echo container
    return
  fi
  if command -v docker >/dev/null 2>&1 \
     && docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'devcontainer-app-1'; then
    echo docker
    return
  fi
  if command -v python3 >/dev/null 2>&1 && [ -f "$ROOT/scripts/dev/ats.py" ]; then
    echo ats
    return
  fi
  echo local
}

# 容器内的仓库根是 /workspace；只有 local 模式用主机路径 ROOT。
project_dir_for_mode() {
  case "$1" in
    container|docker|ats) echo /workspace ;;
    *) echo "$ROOT" ;;
  esac
}

run_in_env() {
  local mode="$1" cmd="$2"
  case "$mode" in
    container) bash -lc "$cmd" ;;
    # 测试/验证必须以工作区属主（uid 1000）运行，禁止 root 写 backend/data 或缓存。
    docker) docker exec -u 1000:1000 -e HOME=/home/vscode devcontainer-app-1 bash -lc "$cmd" ;;
    ats) python3 "$ROOT/scripts/dev/ats.py" exec "$cmd" ;;
    local) bash -lc "$cmd" ;;
    *) echo "未知执行环境: $mode" >&2; return 2 ;;
  esac
}

# 执行命令并把完整输出写入日志；返回命令原始退出码。
run_capture() {
  local mode="$1" cmd="$2" log="$3" rc=0
  set +e
  run_in_env "$mode" "$cmd" >"$log" 2>&1
  rc=$?
  set -e
  return "$rc"
}

# 只把尾部输出回显到上下文，完整日志留在文件里。
print_tail() {
  local log="$1" rc="$2"
  echo "--- 输出（最后 ${TAIL_LINES} 行；完整日志：${log}）---"
  tail -n "$TAIL_LINES" "$log" 2>/dev/null || true
  echo "--- exit=${rc} ---"
}
