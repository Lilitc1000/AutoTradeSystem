#!/bin/bash
# 全品种 5m 长历史重导（deep 模式现含主力连续补齐——修复合约交割空窗/断更）
cd /workspace/backend
export PYTHONPATH=src
SYMS=$(python3 -c "
from futures_trading.common.instrument_registry import known_symbols
print(','.join(known_symbols()))
")
echo "品种数: $(echo "$SYMS" | tr ',' '\n' | wc -l)"
python3 scripts/data/fetch_history.py --symbols "$SYMS" --interval 5m --deep --months 24
echo REIMPORT-DONE
