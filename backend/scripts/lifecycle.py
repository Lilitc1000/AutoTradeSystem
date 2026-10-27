#!/usr/bin/env python3
"""行情数据生命周期管理：tick/1m 只保留最近 N 天，长期只留 bar（可聚合大周期）。

背景：
- tick（或 1m）数据量约为 bar 的 100~200 倍（5.4 万条/品种/天 vs 450 根/天）；
- 用户的策略不交易 3 分钟以下的 K 线，更大周期（3m/5m/15m/60m/4h）
  统一由 1m 或 5m bar 重采样得到（resample_bars，墙钟分桶，与行情软件一致）；
- 因此 tick/1m 只需短期保留（盘中策略调试/复盘），到期清理即可。

用法（容器内）：
    python scripts/lifecycle.py --interval min1 --days 7           # 预览
    python scripts/lifecycle.py --interval min1 --days 7 --apply   # 实际清理
"""

from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pandas as pd  # noqa: E402

from futures_trading.common.beijing_time import pd_now_beijing  # noqa: E402
from futures_trading.common.instrument_registry import known_symbols  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import (  # noqa: E402
    load_bars_df,
    save_bars,
)


def prune(interval: str, days: int, symbols: list[str], *, apply: bool) -> dict[str, int]:
    """按天裁剪：每个品种只保留最近 days 天的数据，返回 {symbol: 保留根数}。"""
    cutoff = pd_now_beijing().normalize() - timedelta(days=days)
    kept: dict[str, int] = {}
    for symbol in symbols:
        df = load_bars_df(symbol, interval)
        if df is None or df.empty:
            continue
        df["ts"] = pd.to_datetime(df["ts"])
        before = len(df)
        recent = df[df["ts"] >= cutoff]
        if len(recent) == before:
            kept[symbol] = before
            continue
        if apply:
            save_bars(recent.sort_values("ts").reset_index(drop=True), symbol, interval)
        kept[symbol] = len(recent)
        print(f"  {symbol}: {before} -> {len(recent)} 根（裁剪 {before - len(recent)}）")
    return kept


def main() -> int:
    parser = argparse.ArgumentParser(description="行情数据生命周期（tick/1m 短期保留）")
    parser.add_argument("--interval", default="min1", help="要裁剪的周期（默认 min1/tick 层）")
    parser.add_argument("--days", type=int, default=7, help="保留最近 N 天（默认 7）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部）")
    parser.add_argument("--apply", action="store_true", help="实际写入（默认仅预览）")
    args = parser.parse_args()

    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()
    print(f"[生命周期] interval={args.interval} 保留 {args.days} 天  品种 {len(symbols)} 个 "
          f"{'(实际清理)' if args.apply else '(预览)'}")
    kept = prune(args.interval, args.days, symbols, apply=args.apply)
    total = sum(kept.values())
    print(f"[完成] 保留总计 {total} 根（interval={args.interval}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
