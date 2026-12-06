#!/usr/bin/env bash
# @owner: agent
# @scope: quality
# @stability: stable
# @since: 2026-12-06
# @doc: scripts/quality/README.md
#
# 质量 ratchet 统一入口（G-01）。设计基线：docs/agents/quality-baseline.md。
#
# 用法：
#   bash scripts/quality/ratchet.sh backend [--staged] [--base REF]
#   bash scripts/quality/ratchet.sh frontend [--staged] [--base REF]
#   bash scripts/quality/ratchet.sh all [--staged] [--base REF]
#   bash scripts/quality/ratchet.sh check [--staged] [--base REF]
#   bash scripts/quality/ratchet.sh baseline [--update --reason 原因] [--scope backend|frontend|all]
#   bash scripts/quality/ratchet.sh explain <指标名|文件路径>
#
# fail-closed：基线缺失/损坏、工具缺失、指标上升一律非 0；不静默跳过。
# 本脚本只做检查与基线维护，不改业务代码。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PYTHON="${PYTHON:-python3}"

die() {
  echo "[ratchet] 失败: $*" >&2
  exit 2
}

info() {
  echo "[ratchet] $*"
}

usage() {
  cat <<'EOF'
用法：
  bash scripts/quality/ratchet.sh backend [--staged] [--base REF]
  bash scripts/quality/ratchet.sh frontend [--staged] [--base REF]
  bash scripts/quality/ratchet.sh all [--staged] [--base REF]
  bash scripts/quality/ratchet.sh check [--staged] [--base REF]
  bash scripts/quality/ratchet.sh baseline [--update --reason 原因] [--scope backend|frontend|all]
  bash scripts/quality/ratchet.sh explain <指标名|文件路径>
EOF
}

find_tool() {
  local name="$1"
  local venv="$ROOT/backend/.venv/bin/$name"
  if [ -x "$venv" ]; then
    printf '%s\n' "$venv"
    return 0
  fi
  if command -v "$name" >/dev/null 2>&1; then
    command -v "$name"
    return 0
  fi
  return 1
}

run_file_size() {
  local scope="$1"
  shift
  "$PYTHON" "$SCRIPT_DIR/file_size.py" check --scope "$scope" "$@"
}

run_metrics() {
  local scope="$1"
  shift
  "$PYTHON" "$SCRIPT_DIR/metrics.py" check --scope "$scope" "$@"
}

container_tool() {
  local name="$1"
  shift
  docker exec devcontainer-app-1 sh -lc "command -v $name >/dev/null 2>&1" || return 1
  docker exec -e PYTHONPATH=src -w /workspace/backend devcontainer-app-1 "$@"
}

run_import_contract() {
  local tool
  if tool="$(find_tool lint-imports)"; then
    ( cd "$ROOT/backend" && PYTHONPATH=src "$tool" --config .importlinter )
    return
  fi
  if docker exec devcontainer-app-1 sh -lc "command -v lint-imports >/dev/null 2>&1"; then
    docker exec -e PYTHONPATH=src -w /workspace/backend devcontainer-app-1 lint-imports --config .importlinter
    return
  fi
  die "缺少 import-linter（lint-imports）。G-01-B 已加入 backend dev 组，需重建镜像后可用；不允许静默跳过。"
}

run_vulture() {
  local tool
  if tool="$(find_tool vulture)"; then
    ( cd "$ROOT/backend" && "$tool" src vulture_whitelist.py --min-confidence 80 )
    return
  fi
  if docker exec devcontainer-app-1 sh -lc "command -v vulture >/dev/null 2>&1"; then
    docker exec -e PYTHONPATH=src -w /workspace/backend devcontainer-app-1 vulture src vulture_whitelist.py --min-confidence 80
    return
  fi
  die "缺少 vulture。G-01-B 已加入 backend dev 组，需重建镜像后可用；不允许静默跳过。"
}

run_backend() {
  local status=0
  run_file_size backend "${STAGED_ARGS[@]}" "${BASE_ARGS[@]}" || status=1
  run_metrics backend "${STAGED_ARGS[@]}" || status=1
  run_import_contract || status=1
  run_vulture || status=1
  return "$status"
}

run_frontend() {
  local status=0
  run_file_size frontend "${STAGED_ARGS[@]}" "${BASE_ARGS[@]}" || status=1
  run_metrics frontend "${STAGED_ARGS[@]}" || status=1
  # 前端 lint/knip/madge 工具不在 G-01-B 后端批次；接入后在此追加 fail-closed 调用。
  return "$status"
}

run_baseline() {
  local status=0
  local fs_args=(--scope "$SCOPE")
  local metrics_args=(--scope "$SCOPE")
  if [ -n "$UPDATE" ]; then
    [ -n "$REASON" ] || die "--update 必须同时提供 --reason <原因>"
    fs_args+=(--update --reason "$REASON")
    metrics_args+=(--update --reason "$REASON")
  fi
  "$PYTHON" "$SCRIPT_DIR/file_size.py" baseline "${fs_args[@]}" || status=1
  "$PYTHON" "$SCRIPT_DIR/metrics.py" baseline "${metrics_args[@]}" || status=1
  return "$status"
}

run_explain() {
  [ -n "$EXPLAIN_TARGET" ] || die "explain 需要指标名或文件路径"
  case "$EXPLAIN_TARGET" in
    backend_*|frontend_*)
      "$PYTHON" "$SCRIPT_DIR/metrics.py" explain "$EXPLAIN_TARGET"
      ;;
    *)
      "$PYTHON" "$SCRIPT_DIR/file_size.py" explain "$EXPLAIN_TARGET" --scope "$SCOPE"
      ;;
  esac
}

CMD="${1:-}"
if [ -z "$CMD" ]; then
  usage >&2
  exit 2
fi
shift

STAGED_ARGS=()
BASE_ARGS=()
UPDATE=""
REASON=""
SCOPE="all"
EXPLAIN_TARGET=""

while [ $# -gt 0 ]; do
  case "$1" in
    --staged)
      STAGED_ARGS=(--staged)
      shift
      ;;
    --base)
      [ $# -ge 2 ] || die "--base 需要参数"
      BASE_ARGS=(--base "$2")
      shift 2
      ;;
    --base=*)
      BASE_ARGS=(--base "${1#--base=}")
      shift
      ;;
    --update)
      UPDATE=1
      shift
      ;;
    --reason)
      [ $# -ge 2 ] || die "--reason 需要参数"
      REASON="$2"
      shift 2
      ;;
    --reason=*)
      REASON="${1#--reason=}"
      shift
      ;;
    --scope)
      [ $# -ge 2 ] || die "--scope 需要参数"
      SCOPE="$2"
      shift 2
      ;;
    --scope=*)
      SCOPE="${1#--scope=}"
      shift
      ;;
    --*)
      die "未知参数: $1"
      ;;
    *)
      EXPLAIN_TARGET="$1"
      shift
      ;;
  esac
done

case "$SCOPE" in
  backend|frontend|all) ;;
  *) die "--scope 只接受 backend|frontend|all" ;;
esac

case "$CMD" in
  backend)
    run_backend
    ;;
  frontend)
    run_frontend
    ;;
  all|check)
    status=0
    run_backend || status=1
    run_frontend || status=1
    exit "$status"
    ;;
  baseline)
    run_baseline
    ;;
  explain)
    run_explain
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    usage >&2
    die "未知命令: $CMD"
    ;;
esac
