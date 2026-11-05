#!/usr/bin/env bash
# 验收证据落盘：创建证据目录 + result.md 模板，或把文件复制进证据目录。
# 证据目录在 backend/data/acceptance/ 下（gitignore，不入库）。
#
# 用法：
#   bash scripts/agent/evidence.sh init --task wave3-w3-01
#   bash scripts/agent/evidence.sh init --task wave3-w3-01 --dir backend/data/acceptance/20261105/wave3-w3-01
#   bash scripts/agent/evidence.sh add --task wave3-w3-01 --file /tmp/ats-agent/r1-xxx.log
#   bash scripts/agent/evidence.sh add --task wave3-w3-01 --file /tmp/api.json --name accounts.json
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

CMD="${1:-}"
shift || true

TASK=""
DEST=""
FILE=""
NAME=""

usage() {
  echo "用法: bash scripts/agent/evidence.sh <init|add> --task <name> [--dir DIR] [--file FILE] [--name NAME]" >&2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --task) TASK="${2:-}"; shift 2 ;;
    --dir) DEST="${2:-}"; shift 2 ;;
    --file) FILE="${2:-}"; shift 2 ;;
    --name) NAME="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1" >&2; usage; exit 2 ;;
  esac
done

if [ -z "$TASK" ]; then
  usage
  exit 2
fi

EVID_DIR="${DEST:-$ROOT/backend/data/acceptance/$(date +%Y%m%d)/$TASK}"

case "$CMD" in
  init)
    mkdir -p "$EVID_DIR"
    if [ ! -f "$EVID_DIR/result.md" ]; then
      cat > "$EVID_DIR/result.md" <<EOF
# ${TASK}

- 时间：$(date '+%F %T')
- 验证人：
- 结论：待判定

## 命令与证据

| # | 命令/操作 | 结果 | 证据文件 |
|---|---|---|---|
| 1 | | | |

## 备注
EOF
    fi
    echo "$EVID_DIR"
    ;;
  add)
    if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
      echo "需要 --file 且文件存在" >&2
      exit 2
    fi
    mkdir -p "$EVID_DIR"
    DEST_FILE="$EVID_DIR/${NAME:-$(basename "$FILE")}"
    cp "$FILE" "$DEST_FILE"
    echo "[added] $DEST_FILE"
    ;;
  *)
    usage
    exit 2
    ;;
esac
