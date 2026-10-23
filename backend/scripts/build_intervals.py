#!/usr/bin/env python3
"""从 5m 本地生成大周期（15m/30m/60m/4h）——减少 TQSDK 请求量（限流应对）。

原理：15m/30m/60m/4h 均为 5 的整数倍（3/6/12/48 根 5m）——聚合结果数学等价：
open=首根 open、high=区间 max、low=区间 min、close=末根 close、volume=求和。
已由 scripts/verify_data.py --cross 交叉验证（与 TQSDK 直接拉取的序列一致）。

用法：
    python3 scripts/build_intervals.py                 # 全品种
    python3 scripts/build_intervals.py --symbols rb,i  # 指定品种
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import known_symbols  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import (  # noqa: E402
    load_bars_df,
    save_bars,
)

TARGETS = {"15m": 3, "30m": 6, "60m": 12, "4h": 48}  # 周期 → 5m 根数


def build_symbol(symbol: str) -> int:
    df5 = load_bars_df(symbol, "5m")
    if df5 is None or df5.empty:
        return 0
    d = df5.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    d = d.sort_values("ts").set_index("ts")
    written = 0
    for interval, factor in TARGETS.items():
        agg = (
            d.resample(f"{factor * 5}min")
            .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
            .dropna(subset=["close"])
            .reset_index()
        )
        if agg.empty:
            continue
        # 保留原 contract 列（按区间末根取值——大周期跨多根，取最后一根的合约）
        if "contract" in df5.columns:
            contract = (
                df5.assign(ts=pd.to_datetime(df5["ts"]))
                .sort_values("ts")
                .set_index("ts")["contract"]
                .resample(f"{factor * 5}min")
                .last()
                .reindex(agg["ts"])  # type: ignore[call-arg]
                .ffill()
                .values
            )
            agg["contract"] = contract
        if "open_interest" in df5.columns:
            oi = (
                df5.assign(ts=pd.to_datetime(df5["ts"]))
                .sort_values("ts")
                .set_index("ts")["open_interest"]
                .resample(f"{factor * 5}min")
                .last()
                .reindex(agg["ts"])  # type: ignore[call-arg]
                .ffill()
                .values
            )
            agg["open_interest"] = oi
        save_bars(agg, symbol, interval)
        written += 1
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description="从 5m 生成大周期 K 线")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全品种）")
    args = parser.parse_args()
    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()
    total = 0
    for sym in symbols:
        n = build_symbol(sym)
        total += n
        if n:
            print(f"  {sym}: 生成 {n} 个周期", flush=True)
    print(f"[完成] 共生成 {total} 个品种/周期组合")
    return 0


if __name__ == "__main__":
    sys.exit(main())
