#!/usr/bin/env python3
"""拉取主力合约历史映射（M4-D 主连链数据基础），增量合并写回。

使用 tqsdk `query_his_cont_quotes()`：KQ.m 主连每个交易日对应的真实合约。
输出 backend/data/main_contract_history.json（gitignore）：
  {"rb": {"2026-01-05": "rb2605", ...}, ...}

安全增量（F-94）：
- 新结果与旧映射**合并**：旧映射中新品结果缺失的品种/日期原样保留；
- 只有覆盖不倒退（品种不丢、每品种最新日期不早于旧值）才原子替换；
- 旧映射 JSON 损坏或结构异常时 fail-closed（不写、保留原文件），不当空映射覆盖；
- 全部品种失败（没有任何新数据）时不写文件，旧映射保持不变；
- 写前备份旧文件到 data/backups/roll/，并记录品种数/最新日期/SHA/备份路径。

用法（容器内，需 TQ_USER/TQ_PASS）：
  PYTHONPATH=src python3 scripts/data/fetch_contract_map.py                 # 默认 --days 1500（约6年）
  PYTHONPATH=src python3 scripts/data/fetch_contract_map.py --symbols rb,hc --days 2000

历史窗口：默认 1500 个交易日（2026-12 时覆盖到 2020-10），不要退回 800——800 会把 2023-07 前
的换月切换截掉；TQ query_his_cont_quotes 实测可回溯到 2016 甚至更早（取决于品种上市日）。
"""

from __future__ import annotations

import argparse
import os
import sys
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from futures_trading.common.instrument_registry import get_instrument, known_symbols
from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT
from scripts.data import contract_map_io as _contract_map_io
from scripts.data.contract_map_io import DEFAULT_HISTORY_DAYS

# 保留脚本原有模块级名字（测试按这些名字调用）；脚本内部同样走共享实现。
_latest_by_symbol = _contract_map_io.latest_by_symbol
latest_date = _contract_map_io.latest_date
merge_maps = _contract_map_io.merge_maps
_normalize = _contract_map_io.normalize_contract
safe_update_mapping = _contract_map_io.safe_update_mapping

DEFAULT_OUT = DATA_ROOT / "main_contract_history.json"
DEFAULT_DAYS = DEFAULT_HISTORY_DAYS
DEFAULT_BACKUP_DIR = DATA_ROOT / "backups" / "roll"
AUDIT_NAME = "main_contract_history.audit.json"


def coverage_error(old: dict[str, dict[str, str]], merged: dict[str, dict[str, str]]) -> str | None:
    """覆盖倒退检查：品种不能丢、每品种最新日期不能早于旧值。返回原因或 None。"""
    old_latest = _latest_by_symbol(old)
    merged_latest = _latest_by_symbol(merged)
    for symbol, day in old_latest.items():
        if symbol not in merged_latest:
            return f"品种 {symbol} 丢失"
        if merged_latest[symbol] < day:
            return f"品种 {symbol} 最新日期倒退：{day} → {merged_latest[symbol]}"
    if len(merged) < len(old):
        return f"品种数倒退：{len(old)} → {len(merged)}"
    return None


update_mapping = partial(
    _contract_map_io.update_mapping,
    # 用 lambda 延迟解析模块全局，测试 monkeypatch merge_maps/coverage_error 仍生效。
    merge=lambda old, new: merge_maps(old, new),
    coverage_error=lambda old, merged: coverage_error(old, merged),
    audit_name=AUDIT_NAME,
    default_backup_dir=DEFAULT_BACKUP_DIR,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="拉取主力连续的历史合约映射（增量合并）")
    parser.add_argument("--symbols", default="", help="逗号分隔；默认全部注册品种")
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help="每个品种回溯交易日数（默认1500≈6年，勿退回800）",
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--dry-run", action="store_true", help="只打印将写入的摘要，不落盘")
    args = parser.parse_args()

    user = os.getenv("TQ_USER", "")
    password = os.getenv("TQ_PASS", "")
    if not user or not password:
        print("缺少 TQ_USER / TQ_PASS", file=sys.stderr)
        return 2

    from tqsdk import TqApi, TqAuth

    symbols = [item.strip() for item in args.symbols.split(",") if item.strip()] if args.symbols else known_symbols()
    api = TqApi(auth=TqAuth(user, password))
    fetched: dict[str, dict[str, str]] = {}
    failed: list[str] = []
    try:
        for index, symbol in enumerate(symbols, start=1):
            try:
                instrument = get_instrument(symbol)
            except KeyError:
                print(f"[跳过] 未注册品种 {symbol}")
                failed.append(symbol)
                continue
            tq_symbol = f"KQ.m@{instrument.exchange.value}.{symbol}"
            try:
                frame = api.query_his_cont_quotes(symbol=tq_symbol, n=args.days)
            except Exception as exc:  # noqa: BLE001 - 单品种查询失败只跳过该品种，继续导出其余合约
                print(f"[跳过] {symbol}: {str(exc)[:100]}")
                failed.append(symbol)
                continue
            mapping: dict[str, str] = {}
            for row in frame.itertuples(index=False):
                values = list(row)
                day = str(values[0])[:10]
                contract = _normalize(values[1] if len(values) > 1 else "")
                if day and contract:
                    mapping[day] = contract
            if mapping:
                fetched[symbol] = mapping
            else:
                failed.append(symbol)
            print(f"[{index}/{len(symbols)}] {symbol}: {len(mapping)} 个交易日")
    finally:
        api.close()

    return update_mapping(
        Path(args.out),
        fetched,
        failed=failed,
        backup_dir=Path(args.backup_dir),
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main())
