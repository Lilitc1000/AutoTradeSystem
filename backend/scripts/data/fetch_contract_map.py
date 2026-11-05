#!/usr/bin/env python3
"""拉取主力合约历史映射（M4-D 主连链数据基础）。

使用 tqsdk `query_his_cont_quotes()`：KQ.m 主连每个交易日对应的真实合约。
输出 backend/data/main_contract_history.json（gitignore）：
  {"rb": {"2026-01-05": "rb2605", ...}, ...}

用法（容器内，需 TQ_USER/TQ_PASS）：
  PYTHONPATH=src python3 scripts/data/fetch_contract_map.py --days 800
  PYTHONPATH=src python3 scripts/data/fetch_contract_map.py --symbols rb,hc --days 2000
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import get_instrument, known_symbols  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402


def _normalize(contract: object) -> str:
    text = str(contract or "")
    return text.split(".")[-1] if "." in text else text


def main() -> int:
    parser = argparse.ArgumentParser(description="拉取主力连续的历史合约映射")
    parser.add_argument("--symbols", default="", help="逗号分隔；默认全部注册品种")
    parser.add_argument("--days", type=int, default=800, help="每个品种回溯交易日数")
    parser.add_argument("--out", default=str(DATA_ROOT / "main_contract_history.json"))
    args = parser.parse_args()

    user = os.getenv("TQ_USER", "")
    password = os.getenv("TQ_PASS", "")
    if not user or not password:
        print("缺少 TQ_USER / TQ_PASS", file=sys.stderr)
        return 2

    from tqsdk import TqApi, TqAuth

    symbols = (
        [item.strip() for item in args.symbols.split(",") if item.strip()]
        if args.symbols
        else known_symbols()
    )
    api = TqApi(auth=TqAuth(user, password))
    out: dict[str, dict[str, str]] = {}
    try:
        for index, symbol in enumerate(symbols, start=1):
            try:
                instrument = get_instrument(symbol)
            except KeyError:
                print(f"[跳过] 未注册品种 {symbol}")
                continue
            tq_symbol = f"KQ.m@{instrument.exchange.value}.{symbol}"
            try:
                frame = api.query_his_cont_quotes(symbol=tq_symbol, n=args.days)
            except Exception as exc:  # noqa: BLE001 - 单品种失败继续
                print(f"[跳过] {symbol}: {str(exc)[:100]}")
                continue
            mapping: dict[str, str] = {}
            for row in frame.itertuples(index=False):
                values = list(row)
                day = str(values[0])[:10]
                contract = _normalize(values[1] if len(values) > 1 else "")
                if day and contract:
                    mapping[day] = contract
            if mapping:
                out[symbol] = mapping
            print(f"[{index}/{len(symbols)}] {symbol}: {len(mapping)} 个交易日")
    finally:
        api.close()

    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    print(f"已写入 {path}（{len(out)} 个品种）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
