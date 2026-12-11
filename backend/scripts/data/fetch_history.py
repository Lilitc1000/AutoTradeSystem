#!/usr/bin/env python3
"""历史行情导入：akshare → Parquet。

用法（容器内）：
    python scripts/data/fetch_history.py --symbols rb,hc,i --interval day
    python scripts/data/fetch_history.py --symbols rb --interval 15m

说明：
- day：全周期日线（akshare 主力连续，回测 5-10 年无压力）
- 15m/60m：akshare 分钟线仅回溯约 1-2 年（上游限制，见 PROJECT.md 调研结论）
- 数据落盘 repo/data/bars/{interval}/{symbol}.parquet（gitignore）
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.contract_codes import contract_codes
from futures_trading.trading.infrastructure.market_data.parquet_store import save_bars

# 合约月份枚举（与 MainContractService 共用 common 实现）
_contract_codes = contract_codes

INTERVAL_ALIAS = {"day": "day", "1m": "1m", "15m": "15m", "60m": "60m", "30m": "30m", "5m": "5m"}


def fetch_daily(symbol: str) -> pd.DataFrame | None:
    """akshare 期货主力连续日线。"""
    import akshare as ak

    # 主力连续合约代码：rb0（新浪主力连续）
    df = ak.futures_main_sina(symbol=f"{symbol}0", start_date="20150101")
    if df is None or df.empty:
        return None
    df = df.rename(
        columns={
            "日期": "ts",
            "开盘价": "open",
            "最高价": "high",
            "最低价": "low",
            "收盘价": "close",
            "成交量": "volume",
            "持仓量": "open_interest",
        }
    )
    df["symbol"] = symbol
    df["interval_minutes"] = 1440
    keep = ["symbol", "interval_minutes", "ts", "open", "high", "low", "close", "volume", "open_interest"]
    return df[[c for c in keep if c in df.columns]]


def fetch_minute(symbol: str, period: str) -> pd.DataFrame | None:
    """akshare 期货分钟线（新浪主力连续 `{symbol}0`；SimNow 仿真时间线）。

    `{symbol}连续` 代码已失效（上游返回空列 → ValueError），须用 `{symbol}0`。
    """
    import akshare as ak

    df = ak.futures_zh_minute_sina(symbol=f"{symbol}0", period=period)
    if df is None or df.empty:
        return None
    df = df.rename(columns={"datetime": "ts", "date": "ts"})
    df["symbol"] = symbol
    df["interval_minutes"] = int(period)
    keep = ["symbol", "interval_minutes", "ts", "open", "high", "low", "close", "volume", "hold"]
    df = df[[c for c in keep if c in df.columns]].rename(columns={"hold": "open_interest"})
    return df





def fetch_minute_deep(symbol: str, period: str, months: int = 24) -> pd.DataFrame | None:
    """多合约月份拼接 + 主力连续补齐的分钟历史（免费源最长连续序列）。

    两个数据源互补：
    - 多合约拼接（{symbol}{YYMM}）：长历史（约 2 年），但临近交割的合约数据会
      枯竭、主力切换处出现空窗（实测 rb 2026-10 每日根数递减直至断更）；
    - 主力连续（{symbol}0）：最近约 1 个月完整无空窗——用于补齐尾部。

    注意：不同合约间价格存在跳空（未做复权）——回测建议按合约段使用，
    或在上层做比例复权；本函数只负责拼接去重（同 ts 以主力连续为准）。
    """
    import akshare as ak

    frames: list[pd.DataFrame] = []
    # 1) 多合约长历史。合约按时间正序（旧→新）：主力切换期相邻交割月窗口重叠
    #    （如 rb2609/rb2610 在 9 月都有数据），新合约是接管者应优先——
    #    drop_duplicates keep="last" 保留后放者，故新的放后面。
    for code in reversed(_contract_codes(symbol, months)):
        try:
            df = ak.futures_zh_minute_sina(symbol=code, period=period)
        except Exception:  # noqa: BLE001 - 该月份合约不存在（新浪返回空/报错），换下一合约
            continue
        if df is None or df.empty:
            continue
        df = df.rename(columns={"datetime": "ts", "date": "ts"}).copy()
        df["symbol"] = symbol
        df["interval_minutes"] = int(period)
        df["contract"] = code
        keep = ["symbol", "interval_minutes", "ts", "open", "high", "low", "close", "volume", "hold", "contract"]
        frames.append(df[[c for c in keep if c in df.columns]].rename(columns={"hold": "open_interest"}))
    # 2) 主力连续（后放，drop_duplicates keep="last" 时优先——补齐尾部空窗/断更）
    try:
        df0 = ak.futures_zh_minute_sina(symbol=f"{symbol}0", period=period)
        if df0 is not None and not df0.empty:
            df0 = df0.rename(columns={"datetime": "ts", "date": "ts"}).copy()
            df0["symbol"] = symbol
            df0["interval_minutes"] = int(period)
            df0["contract"] = f"{symbol}0"
            keep = ["symbol", "interval_minutes", "ts", "open", "high", "low", "close", "volume", "hold", "contract"]
            frames.append(
                df0[[c for c in keep if c in df0.columns]].rename(columns={"hold": "open_interest"})
            )
    except Exception:  # noqa: BLE001 - 主力连续不可用时分钟历史仍可用，忽略该段
        pass
    if not frames:
        return None
    merged = pd.concat(frames, ignore_index=True)
    merged["ts"] = pd.to_datetime(merged["ts"])
    merged = merged.drop_duplicates(subset=["ts"], keep="last").sort_values("ts").reset_index(drop=True)
    # 默认不复权（原始价）——与期货软件默认行为一致，且保证与实时 min1 数据
    # （CTP 实际价）同基准；get_bars 合并处不会出现价格断崖。
    # （曾实验差价复权：切换点无跳空，但实时段未复权导致两段基准差约千点，
    #  近期 K 线完全错乱——复权若要启用必须全链路一致，列为后续可选开关。）
    return _pick_daily_main(merged)


def _pick_daily_main(df: pd.DataFrame) -> pd.DataFrame:
    """按日选主力合约（当日成交量最大者），消除主力切换期的合约交错。

    相邻交割月的分钟 bar 时间戳并不对齐（各合约成交节奏不同），直接拼接会
    出现两合约 bar 交错抖动。期货软件的主力连续即按日（或按分钟）判定主力，
    这里用日粒度：每日只保留成交量最大的合约——切换点是干净的日界硬切换。
    """
    if "contract" not in df.columns or df.empty:
        return df
    work = df.copy()
    work["_date"] = work["ts"].dt.date
    vol = work.groupby(["_date", "contract"])["volume"].sum()
    main = vol.groupby(level="_date").idxmax().map(lambda pair: pair[1])
    work["_main"] = work["_date"].map(main)
    out = work[work["contract"] == work["_main"]].copy()

    # 僵尸数据过滤：临近交割的旧合约会进入"有 bar 无成交"的枯竭态
    # （实测 rb2609 在 2026-09-10/11 大量 volume=0、价格钉死一条线）——
    # 期货软件遇此直接断档（空档）而非展示假数据。判定：当日零量 bar 占比
    # >60%，或当日总量低于全序列日总量中位数的 10%。
    day_stats = out.groupby("_date").agg(
        zero_ratio=("volume", lambda v: float((v <= 0).mean())),
        total_vol=("volume", "sum"),
    )
    if not day_stats.empty:
        median_vol = float(day_stats["total_vol"].median())
        vol_floor = median_vol * 0.1 if median_vol > 0 else 0.0
        zombie_days = day_stats.index[
            (day_stats["zero_ratio"] > 0.6) | ((day_stats["total_vol"] < vol_floor) & (day_stats["total_vol"] > 0))
        ]
        out = out[~out["_date"].isin(zombie_days)]
    return out.drop(columns=["_date", "_main"]).reset_index(drop=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="akshare 期货历史数据 → Parquet")
    parser.add_argument(
        "--symbols",
        default="",
        help="逗号分隔，如 rb,hc,i（与 --all-symbols 二选一）",
    )
    parser.add_argument("--interval", default="day", choices=list(INTERVAL_ALIAS))
    parser.add_argument(
        "--deep",
        action="store_true",
        help="分钟周期：枚举多个合约月份拼接成长历史（每个合约约 1 个月）",
    )
    parser.add_argument("--months", type=int, default=24, help="--deep 时回溯的合约月份数")
    parser.add_argument("--all-symbols", action="store_true", help="导入品种目录中的全部品种")
    args = parser.parse_args()

    from futures_trading.common.instrument_registry import known_symbols  # noqa: PLC0415

    symbols = (
        known_symbols()
        if args.all_symbols
        else [s.strip() for s in args.symbols.split(",") if s.strip()]
    )

    interval = INTERVAL_ALIAS[args.interval]
    for symbol in symbols:
        print(f"[fetch] {symbol} ({interval}{' deep' if args.deep else ''}) ...", flush=True)
        try:
            if interval == "day":
                df = fetch_daily(symbol)
            else:
                period = {"1m": "1", "15m": "15", "30m": "30", "60m": "60", "5m": "5"}[interval]
                df = (
                    fetch_minute_deep(symbol, period, args.months)
                    if args.deep
                    else fetch_minute(symbol, period)
                )
        except Exception as exc:  # noqa: BLE001 - 单品种抓取失败记录后跳过，继续下一品种
            print(f"  [失败] {type(exc).__name__}: {exc}")
            continue
        if df is None or df.empty:
            print("  [空] 无数据返回")
            continue
        df["ts"] = pd.to_datetime(df["ts"])
        path = save_bars(df, symbol, interval)
        span = f"{df['ts'].min():%Y-%m-%d} ~ {df['ts'].max():%Y-%m-%d}"
        print(f"  [完成] {len(df)} 根（{span}）-> {path}")
    print("done", datetime.now().isoformat(timespec="seconds"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
