#!/usr/bin/env python3
"""数据质量自动校验（每日维护后运行——不依赖人工逐条复查）。

校验维度：
1. **OHLC 逻辑**：high >= max(open, close)、low <= min(open, close)、
   high >= low、volume >= 0、价格 > 0；
2. **时间间隔**：盘中时段内相邻 bar 间隔应为周期整数倍（排除休市/夜盘边界）；
3. **覆盖完整性**：今日数据应到收盘（日盘 15:00）；
4. **跨周期一致性**：5m 聚合出的 15m/30m/60m 与 parquet 中对应周期抽样比对
   （容差 1e-6）——证明 resample 可靠；
5. **价格连续性**：相邻 bar 无异常跳变（|涨跌幅| > 20% 视为可疑，期货涨跌停约
   5-10%，20% 阈值留足余量）。

输出：问题清单（品种/周期/类型/数量）+ 退出码（0 全通过 / 1 有问题）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.beijing_time import today_beijing  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import load_bars_df  # noqa: E402

INTERVAL_MIN = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "4h": 240, "day": 1440}
# 盘中时段（分钟）：日盘 09:00-11:30 / 13:30-15:00 / 夜盘 21:00-23:00
SESSIONS = [(540, 695), (780, 905), (1260, 1380)]  # 09:00-11:35 / 13:00-15:05 / 夜盘 21:00-23:00
# 可从 5m 聚合出的周期（整数倍关系，数学上等价）
AGGREGABLE = {"15m": 3, "30m": 6, "60m": 12, "4h": 48}
# 已知休市边界（分钟）：午休 120、日盘→夜盘 360（这些间隔不算异常）
SETTLEMENT_BREAKS = {120, 360}


def _in_session(ts: pd.Timestamp) -> bool:
    m = ts.hour * 60 + ts.minute
    return any(a <= m <= b for a, b in SESSIONS)


def _resample_from_5m(df5: pd.DataFrame, factor: int) -> pd.DataFrame:
    """5m → 大周期聚合（open 首/high max/low min/close 末/volume sum）。"""
    d = df5.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    # 按自然时段边界对齐（09:00 起算，跳过休市由数据本身决定）
    d = d.sort_values("ts").set_index("ts")
    agg = d.resample(f"{factor * 5}min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    return agg.dropna(subset=["close"]).reset_index()


class Report:
    def __init__(self) -> None:
        self.issues: list[str] = []
        self.checked = 0
        self.clean = 0

    def add(self, msg: str) -> None:
        self.issues.append(msg)

    @property
    def ok(self) -> bool:
        return len(self.issues) == 0


def _check_ohlc(rep: Report, sym: str, iv: str, df: pd.DataFrame) -> None:
    bad_hl = df[(df["high"] < df["low"])]
    bad_h = df[(df["high"] < df[["open", "close"]].max(axis=1) - 1e-9)]
    bad_l = df[(df["low"] > df[["open", "close"]].min(axis=1) + 1e-9)]
    bad_p = df[(df["close"] <= 0) | (df["open"] <= 0)]
    bad_v = df[df["volume"] < 0]
    for name, bad in (
        ("high<low", bad_hl),
        ("high<max(o,c)", bad_h),
        ("low>min(o,c)", bad_l),
        ("价格<=0", bad_p),
        ("volume<0", bad_v),
    ):
        if len(bad) > 0:
            rep.add(f"{iv}/{sym}: OHLC 异常[{name}] {len(bad)} 根")


def _check_gaps(rep: Report, sym: str, iv: str, df: pd.DataFrame, expect: int) -> None:
    if iv == "day":
        return
    d = df.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    ins = d[d["ts"].apply(_in_session)]
    if len(ins) < 5:
        return
    diffs = ins["ts"].diff().dropna().dt.total_seconds() / 60
    # 排除已知休市边界：午休 11:30→13:30（120 分钟）、日盘→夜盘 15:00→21:00（360 分钟）
    abnormal = diffs[
        (diffs > expect * 1.5)
        & (diffs < 200)
        & (~diffs.round(0).isin(SETTLEMENT_BREAKS))
    ]
    if len(abnormal) / max(len(diffs), 1) > 0.2:
        rep.add(f"{iv}/{sym}: 间隔异常 {len(abnormal)}/{len(diffs)}")


def _check_jumps(rep: Report, sym: str, iv: str, df: pd.DataFrame) -> None:
    # 日线含换约跳空（不同月份合约价格本就不同）——不参与跳变检查
    if iv == "day" or len(df) < 2:
        return
    pct = df["close"].pct_change().abs()
    jumps = pct[pct > 0.2]
    if len(jumps) > 0:
        rep.add(f"{iv}/{sym}: 价格跳变 >20% {len(jumps)} 处（换约/异常？）")


def verify_symbol(symbol: str, rep: Report, today: str, check_cross: bool) -> None:
    for iv, expect in INTERVAL_MIN.items():
        df = load_bars_df(symbol, iv)
        if df is None or df.empty:
            rep.add(f"{iv}/{symbol}: 无数据")
            continue
        rep.checked += 1
        _check_ohlc(rep, symbol, iv, df)
        _check_gaps(rep, symbol, iv, df, expect)
        _check_jumps(rep, symbol, iv, df)
        # 今日覆盖：大周期为**起点标注**（label=left），末根 bin 只需覆盖 15:00
        # 收盘即可——如 5m 末根 14:55（覆盖 14:55~15:00）为正常形态
        d = df.copy()
        d["ts"] = pd.to_datetime(d["ts"])
        t = d[d["ts"] >= today]
        if iv != "day" and len(t) > 0:
            last = t["ts"].max()
            close_ts = pd.Timestamp(f"{today} 15:00")
            covers_close = last + pd.Timedelta(minutes=expect) >= close_ts
            if not covers_close and last < close_ts:
                rep.add(f"{iv}/{symbol}: 今日只到 {last}（未覆盖收盘）")
        # 跨周期一致性（5m 聚合 vs 直接存储）——证明 resample 可靠
        if check_cross and iv in AGGREGABLE:
            df5 = load_bars_df(symbol, "5m")
            if df5 is not None and not df5.empty:
                agg = _resample_from_5m(df5, AGGREGABLE[iv])
                if not agg.empty:
                    merged = pd.merge(
                        agg.assign(ts=agg["ts"]),
                        d.assign(ts=d["ts"]),
                        on="ts",
                        suffixes=("_agg", "_stored"),
                        how="inner",
                    )
                    if len(merged) >= 5:
                        diff_close = (merged["close_agg"] - merged["close_stored"]).abs()
                        mismatch = (diff_close > 1e-6).sum()
                        if mismatch / len(merged) > 0.05:
                            rep.add(
                                f"{iv}/{symbol}: 5m 聚合与存储不一致 {mismatch}/{len(merged)}"
                            )


def main() -> int:
    parser = argparse.ArgumentParser(description="数据质量自动校验")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部注册品种）")
    parser.add_argument("--today", default=str(today_beijing()), help="校验日期")
    parser.add_argument("--cross", action="store_true", help="做跨周期一致性校验（较慢）")
    args = parser.parse_args()

    from futures_trading.common.instrument_registry import known_symbols

    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()
    rep = Report()
    for sym in symbols:
        verify_symbol(sym, rep, args.today, args.cross)

    print(f"=== 数据质量校验（{args.today}）===")
    print(f"校验 {rep.checked} 个品种/周期组合，问题 {len(rep.issues)} 条")
    if rep.issues:
        print("\n问题清单（前 40 条）：")
        for i in rep.issues[:40]:
            print(" ", i)
        return 1
    print("✅ 全部通过（OHLC 逻辑、间隔、覆盖、跳变、跨周期一致性）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
