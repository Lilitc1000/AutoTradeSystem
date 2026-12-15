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
#   bash scripts/quality/ratchet.sh explain <指标名|文件路径|helper:名称|dup:范围>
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
  bash scripts/quality/ratchet.sh docs
  bash scripts/quality/ratchet.sh baseline [--update --reason 原因] [--scope backend|frontend|all]
  bash scripts/quality/ratchet.sh explain <指标名|文件路径|helper:名称|dup:范围>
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

run_noqa_policy() {
  local scope="$1"
  shift
  "$PYTHON" "$SCRIPT_DIR/noqa_policy.py" check --scope "$scope" "$@"
}

run_typeignore_policy() {
  local scope="$1"
  shift
  "$PYTHON" "$SCRIPT_DIR/typeignore_policy.py" check --scope "$scope" "$@"
}

run_test_helpers() {
  local scope="$1"
  shift
  "$PYTHON" "$SCRIPT_DIR/test_helpers.py" check --scope "$scope" "$@"
}

run_duplication() {
  local scope="$1"
  shift
  "$PYTHON" "$SCRIPT_DIR/duplication.py" check --scope "$scope" "$@"
}

run_naming_comments() {
  local scope="$1"
  shift
  "$PYTHON" "$SCRIPT_DIR/naming_comments.py" check --scope "$scope" "$@"
}

run_frontend_boundaries() {
  "$PYTHON" "$SCRIPT_DIR/frontend_boundaries.py" check
}

run_suppression_policy() {
  "$PYTHON" "$SCRIPT_DIR/suppression_policy.py" check "$@"
}

run_ui_copy() {
  "$PYTHON" "$SCRIPT_DIR/ui_copy.py" check --scope frontend
}
run_docs_check() {
  "$PYTHON" "$SCRIPT_DIR/docs_check.py" check
}
run_docs_check() {
  "$PYTHON" "$SCRIPT_DIR/docs_check.py" check
}

run_frontend_boundaries_baseline() {
  local args=()
  if [ -n "$UPDATE" ]; then
    args+=(--update --reason "$REASON")
  fi
  "$PYTHON" "$SCRIPT_DIR/frontend_boundaries.py" baseline "${args[@]}"
}

run_domain_registry() {
  "$PYTHON" "$SCRIPT_DIR/domain_registry.py" check
}

run_module_boundaries() {
  "$PYTHON" "$SCRIPT_DIR/module_boundaries.py" check \
    --config "$ROOT/backend/.module-boundaries.toml"
}

run_module_boundaries_baseline() {
  local args=(--config "$ROOT/backend/.module-boundaries.toml")
  if [ -n "$UPDATE" ]; then
    args+=(--update --reason "$REASON")
  fi
  "$PYTHON" "$SCRIPT_DIR/module_boundaries.py" baseline "${args[@]}"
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
  run_noqa_policy all "${STAGED_ARGS[@]}" "${BASE_ARGS[@]}" || status=1
  run_typeignore_policy all "${STAGED_ARGS[@]}" "${BASE_ARGS[@]}" || status=1
  run_test_helpers backend "${STAGED_ARGS[@]}" || status=1
  run_naming_comments backend "${STAGED_ARGS[@]}" || status=1
  run_duplication backend "${STAGED_ARGS[@]}" || status=1
  run_domain_registry || status=1
  run_module_boundaries || status=1
  run_import_contract || status=1
  run_docs_check || status=1
  run_docs_check || status=1
  run_vulture || status=1
  return "$status"
}

run_frontend() {
  local status=0
  run_file_size frontend "${STAGED_ARGS[@]}" "${BASE_ARGS[@]}" || status=1
  run_metrics frontend "${STAGED_ARGS[@]}" || status=1
  run_test_helpers frontend "${STAGED_ARGS[@]}" || status=1
  run_naming_comments frontend "${STAGED_ARGS[@]}" || status=1
  run_duplication frontend "${STAGED_ARGS[@]}" || status=1
  run_frontend_boundaries || status=1
  run_suppression_policy "${STAGED_ARGS[@]}" || status=1
  run_ui_copy || status=1
  run_docs_check || status=1
  # 前端 ESLint/knip/madge 不在本入口：见 frontend/package.json 的 quality 脚本。
  return "$status"
}

run_baseline() {
  local status=0
  local common_args=(--scope "$SCOPE")
  local fs_args=(--scope "$SCOPE")
  if [ -n "$UPDATE" ]; then
    [ -n "$REASON" ] || die "--update 必须同时提供 --reason <原因>"
    fs_args+=(--update --reason "$REASON")
    common_args+=(--update --reason "$REASON")
  fi
  "$PYTHON" "$SCRIPT_DIR/file_size.py" baseline "${fs_args[@]}" || status=1
  "$PYTHON" "$SCRIPT_DIR/metrics.py" baseline "${common_args[@]}" || status=1
  "$PYTHON" "$SCRIPT_DIR/test_helpers.py" baseline "${common_args[@]}" || status=1
  "$PYTHON" "$SCRIPT_DIR/naming_comments.py" baseline "${common_args[@]}" || status=1
  "$PYTHON" "$SCRIPT_DIR/duplication.py" baseline "${common_args[@]}" || status=1
  case "$SCOPE" in
    backend|all)
      run_module_boundaries_baseline || status=1
      # noqa baseline 固定六范围全量，不接受 --scope（S1）；只透传更新参数。
      local noqa_args=()
      if [ -n "$UPDATE" ]; then
        noqa_args+=(--update --reason "$REASON")
      fi
      "$PYTHON" "$SCRIPT_DIR/noqa_policy.py" baseline "${noqa_args[@]}" || status=1
      # type ignore baseline 同样是六范围全量快照，不接受 --scope。
      local typeignore_args=()
      if [ -n "$UPDATE" ]; then
        typeignore_args+=(--update --reason "$REASON")
      fi
      "$PYTHON" "$SCRIPT_DIR/typeignore_policy.py" baseline "${typeignore_args[@]}" || status=1
      ;;
  esac
  case "$SCOPE" in
    frontend|all)
      run_frontend_boundaries_baseline || status=1
      ;;
  esac
  return "$status"
}

run_explain() {
  [ -n "$EXPLAIN_TARGET" ] || die "explain 需要指标名/文件路径/helper:名称/dup:范围"
  case "$EXPLAIN_TARGET" in
    helper:*)
      "$PYTHON" "$SCRIPT_DIR/test_helpers.py" explain "${EXPLAIN_TARGET#helper:}" --scope "$SCOPE"
      ;;
    dup|dup:*)
      local dup_scope="${EXPLAIN_TARGET#dup}"
      dup_scope="${dup_scope#:}"
      [ -n "$dup_scope" ] || dup_scope="$SCOPE"
      "$PYTHON" "$SCRIPT_DIR/duplication.py" explain --scope "$dup_scope"
      ;;
    backend_*|frontend_*)
      "$PYTHON" "$SCRIPT_DIR/metrics.py" explain "$EXPLAIN_TARGET"
      ;;
    naming|naming:*)
      local naming_scope="${EXPLAIN_TARGET#naming}"
      naming_scope="${naming_scope#:}"
      [ -n "$naming_scope" ] || naming_scope="$SCOPE"
      "$PYTHON" "$SCRIPT_DIR/naming_comments.py" explain --scope "$naming_scope"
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
  docs)
    run_docs_check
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
