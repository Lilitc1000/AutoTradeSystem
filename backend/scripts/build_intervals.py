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

# 周期 → 聚合源（分钟）：3m/5m 从 1m（近端优先，补直接拉取的缺口）；
# 15m/30m/60m/4h 双源（5m 长历史 + 1m 近端覆盖——1m 排批次最前最不易被限流砍）
TARGETS_5M = {"15m": 3, "30m": 6, "60m": 12, "4h": 48}
TARGETS_1M = {"3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "4h": 240}


def _resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    d = df.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    d = d.sort_values("ts").set_index("ts")
    agg = (
        d.resample(f"{minutes}min")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["close"])
        .reset_index()
    )
    return agg


def build_symbol(symbol: str) -> int:
    df5 = load_bars_df(symbol, "5m")
    df1 = load_bars_df(symbol, "1m")
    if (df5 is None or df5.empty) and (df1 is None or df1.empty):
        return 0
    written = 0
    # 1) 5m 聚合（长历史——50 天窗口）
    agg5: dict[str, pd.DataFrame] = {}
    if df5 is not None and not df5.empty:
        for interval, factor in TARGETS_5M.items():
            agg5[interval] = _resample(df5, factor * 5)
    # 2) 1m 聚合（近端——10 天窗口，排批次最前最不易被限流砍）
    agg1: dict[str, pd.DataFrame] = {}
    if df1 is not None and not df1.empty:
        for interval, minutes in TARGETS_1M.items():
            agg1[interval] = _resample(df1, minutes)
    # 3) 合并：1m 聚合结果覆盖同 ts 的 5m 聚合（近端更新鲜）；3m/5m 仅 1m 源
    for interval in set(agg5) | set(agg1):
        parts = [a for a in (agg5.get(interval), agg1.get(interval)) if a is not None and not a.empty]
        if not parts:
            continue
        agg = (
            pd.concat(parts, ignore_index=True)
            .drop_duplicates(subset=["ts"], keep="last")
            .sort_values("ts")
            .reset_index(drop=True)
        )
        if agg.empty:
            continue
        # 与现有数据合并（1m 聚合只覆盖同 ts 的近端，**保留原有长历史**——
        # 曾因直接覆盖把 TQSDK 50 天 5m 冲成 8 天）
        existing = load_bars_df(symbol, interval)
        if existing is not None and not existing.empty:
            existing["ts"] = pd.to_datetime(existing["ts"])
            agg = (
                pd.concat([existing, agg], ignore_index=True)
                .drop_duplicates(subset=["ts"], keep="last")
                .sort_values("ts")
                .reset_index(drop=True)
            )
        # 保留原 contract/open_interest 列（大周期跨多根，取区间末根的值）。
        # 注意：重采样周期必须按**当前 interval** 推导，不能用上面聚合循环里
        # 残留的 factor 变量——那是 TARGETS_5M 的最后一个值（恒为 48，即 4h），
        # 会导致 15m/30m/60m 的 contract 按 4h 取末根、与 bar 错位。
        minutes = TARGETS_1M[interval]
        if "contract" in df5.columns:
            contract = (
                df5.assign(ts=pd.to_datetime(df5["ts"]))
                .sort_values("ts")
                .set_index("ts")["contract"]
                .resample(f"{minutes}min")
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
                .resample(f"{minutes}min")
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
