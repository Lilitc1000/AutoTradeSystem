#!/usr/bin/env python3
"""从 1m 本地生成所有周期（3m/5m/15m/30m/60m/4h）——仅需从 TQSDK 拉 1m+day。

原理：3m/5m/15m/30m/60m/4h 均为 1m 的整数倍——聚合结果数学等价：
open=首根 open、high=区间 max、low=区间 min、close=末根 close、volume=求和。

用法：
    python3 scripts/data/build_intervals.py                 # 全品种
    python3 scripts/data/build_intervals.py --symbols rb,i  # 指定品种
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

# 所有周期均从 1m 直接聚合生成（3m/5m/15m/30m/60m/4h），不再依赖 5m 中转
# 这样只需从 TQSDK 拉 1m+day，其余周期完全本地生成
TARGETS_1M = {"3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "4h": 240}


def _resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    d = df.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    d = d.sort_values("ts").set_index("ts")
    # label="left"：对齐快期/tqsdk 的**起点**标注惯例（15m: 09:00…10:00、10:30…；
    # 60m: 09:00/10:00/11:00/13:00/14:00/21:00/22:00）。1m 数据已统一为
    # START 戳且干净，休盘 [10:15,10:30) 无 bar 自动丢弃，幽灵 bar 不会复现
    #（历史上出现过的 10:30 幽灵是 END/START 混存所致，非左标签本身的问题）
    agg = (
        d.resample(f"{minutes}min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["close"])
        .reset_index()
    )
    return agg


def _attach_source_columns(df1: pd.DataFrame, agg: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """把 1m 源行的 contract/open_interest（区间末值）挂到聚合结果上。

    F-104：只在 1m 聚合实际覆盖的 ts 上赋值。历史行（1m 未覆盖的 ts）的
    contract/OI 由合并阶段原样保留，不能被整列 reindex 覆盖成 NaN 或连续码。
    """
    if agg.empty:
        return agg
    source = df1.assign(ts=pd.to_datetime(df1["ts"])).sort_values("ts").set_index("ts")
    for column in ("contract", "open_interest"):
        if column not in source.columns:
            continue
        # 不做 ffill：换月边界某桶全 NaN 时向前填充会用旧合约/旧 OI 冒充
        # 当前桶；NaN 留给 combine_first 用同 ts 历史值补齐，无历史值则保持
        # NaN 由 _check_no_nan_overwrite / 数据校验暴露。
        values = (
            source[column]
            .resample(f"{minutes}min", label="left", closed="left")
            .last()
            .reindex(agg["ts"])
        )
        agg[column] = values.to_numpy()
    return agg


def _check_no_nan_overwrite(
    before: pd.DataFrame, after: pd.DataFrame, columns: tuple[str, ...]
) -> None:
    """合并自检：before 中非空的列值不得在 after 中变成 NaN。

    F-104：1m 聚合只能覆盖它实际覆盖的 ts；若历史行的 contract/OI 被清空，
    说明覆盖逻辑回归——直接抛错阻止写盘（fail-closed），不要静默落 NaN。
    入参 DataFrame 的索引均为 ts。
    """
    for column in columns:
        if column not in before.columns or column not in after.columns:
            continue
        previous = before[column]
        current = after[column].reindex(previous.index)
        overwritten = (previous.notna() & current.isna()).to_numpy()
        if overwritten.any():
            first = previous.index[overwritten][0]
            raise ValueError(f"{column} 被 NaN 覆盖（首个 ts={first}），拒绝写入 {column}")


def build_symbol(symbol: str, replace: bool = False) -> int:
    df1 = load_bars_df(symbol, "1m")
    if df1 is None or df1.empty:
        return 0
    written = 0
    # 从 1m 直接聚合生成所有目标周期
    for interval, minutes in TARGETS_1M.items():
        agg = _attach_source_columns(df1, _resample(df1, minutes), minutes)
        if agg.empty:
            continue
        # 与现有数据合并（保留原有长历史，仅用 1m 聚合覆盖同 ts 的近端）；
        # --replace 时整文件替换（1m 时间约定修正后重建必须用，避免残留旧标签 bar）
        existing = None if replace else load_bars_df(symbol, interval)
        if existing is not None and not existing.empty:
            existing = existing.copy()
            existing["ts"] = pd.to_datetime(existing["ts"])
            existing = (
                existing.sort_values("ts")
                .drop_duplicates(subset=["ts"], keep="last")
                .set_index("ts")
            )
            # agg 优先（同 ts 用 1m 聚合值覆盖），agg 缺失的 contract/OI 用
            # 历史行回填；1m 未覆盖的 ts 只存在于 existing，原样保留。
            merged = agg.set_index("ts").combine_first(existing)
            _check_no_nan_overwrite(existing, merged, ("contract", "open_interest"))
            agg = merged.reset_index().sort_values("ts").reset_index(drop=True)
        save_bars(agg, symbol, interval)
        written += 1
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description="从 1m 直接生成所有周期 K 线（3m/5m/15m/30m/60m/4h）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全品种）")
    parser.add_argument(
        "--replace",
        action="store_true",
        help="整文件替换（不与现有合并）——1m 时间约定修正后重建必须使用",
    )
    args = parser.parse_args()
    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()
    total = 0
    for sym in symbols:
        n = build_symbol(sym, replace=args.replace)
        total += n
        if n:
            print(f"  {sym}: 生成 {n} 个周期", flush=True)
    print(f"[完成] 共生成 {total} 个品种/周期组合")
    return 0


if __name__ == "__main__":
    sys.exit(main())
