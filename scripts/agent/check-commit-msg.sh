#!/usr/bin/env bash
# @owner: agent
# @scope: dev
# @stability: stable
# @since: 2026-11-07
# @doc: docs/agents/workflow.md §10
# 提交信息正文规范检查：按改动范围强制 Why / What / Verification / Refs。
set -u

MSG="${1:-}"
if [ -z "$MSG" ] || [ ! -f "$MSG" ]; then
  echo "[gate][error] commit-msg: 缺少提交信息文件" >&2
  exit 1
fi

cd "$(git rev-parse --show-toplevel)" || exit 1

SUBJECT="$(head -n 1 "$MSG")"

# git 自动生成的消息不检查
case "$SUBJECT" in
  Merge\ *|Revert\ \"*|revert*|fixup!*|squash!*|amend!*) exit 0 ;;
esac

TYPE="$(printf '%s' "$SUBJECT" | sed -E 's/^([a-z]+)\(.*/\1/')"

# commit-msg 阶段看暂存区；空提交/只改 message 时 COUNT=0
FILES="$(git diff --cached --name-only --diff-filter=ACMR 2>/dev/null || true)"
COUNT="$(printf '%s\n' "$FILES" | grep -c . || true)"

CODE=0
if printf '%s\n' "$FILES" | grep -qE '^(backend/src/|backend/tests/|backend/migrations/|backend/alembic/|frontend/src/|frontend/tests/|scripts/|\.devcontainer/)'; then
  CODE=1
fi

NEED=0
case "$TYPE" in
  feat|fix|refactor|perf) NEED=1 ;;
esac
[ "$COUNT" -ge 2 ] && NEED=1
[ "$CODE" -eq 1 ] && NEED=1

# 纯文案/单文件 docs/chore 可只写标题
if [ "$NEED" -eq 0 ]; then
  exit 0
fi

BODY="$(mktemp)"
trap 'rm -f "$BODY"' EXIT
tail -n +2 "$MSG" > "$BODY"

missing=()
order_bad=0
last=0
for label in Why What Verification Refs; do
  line="$(grep -n "^${label}:" "$BODY" | head -1 | cut -d: -f1 || true)"
  if [ -z "$line" ]; then
    missing+=("$label")
    continue
  fi
  if [ "$line" -le "$last" ]; then
    order_bad=1
  fi
  last="$line"
done

print_help() {
  cat >&2 <<'EOF'
[gate][error] 提交信息正文不符合 docs/agents/workflow.md §10
必需（按顺序，标签独占一行，内容另起一行）：
Why:
- 问题/目标/影响面
What:
- 改动分点
Verification:
- 命令/结果/证据；未跑写明原因
Refs:
- F/R/B/G 编号或文档路径
EOF
}

if [ ${#missing[@]} -gt 0 ]; then
  echo "[gate][error] 缺少正文段: ${missing[*]}" >&2
  print_help
  exit 1
fi

if [ "$order_bad" -eq 1 ]; then
  echo "[gate][error] 正文段顺序必须为 Why → What → Verification → Refs" >&2
  print_help
  exit 1
fi

section_has_content() {
  local label="$1" stop="$2"
  awk -v start="^${label}:" -v stop="$stop" '
    $0 ~ start {sec=1; next}
    sec && stop != "" && $0 ~ stop {exit}
    sec && NF > 0 {found=1}
    END {exit found ? 0 : 1}
  ' "$BODY"
}

empty=()
section_has_content Why '^What:' || empty+=("Why")
section_has_content What '^Verification:' || empty+=("What")
section_has_content Verification '^Refs:' || empty+=("Verification")
section_has_content Refs '' || empty+=("Refs")

if [ ${#empty[@]} -gt 0 ]; then
  echo "[gate][error] 正文段没有内容: ${empty[*]}" >&2
  print_help
  exit 1
fi

exit 0
