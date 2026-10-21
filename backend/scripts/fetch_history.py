#!/usr/bin/env python3
"""历史行情导入：akshare → Parquet。

用法（容器内）：
    python scripts/fetch_history.py --symbols rb,hc,i --interval day
    python scripts/fetch_history.py --symbols rb --interval 15m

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

from futures_trading.trading.infrastructure.parquet_store import save_bars  # noqa: E402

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


def _contract_codes(symbol: str, months: int) -> list[str]:
    """枚举合约月份代码（{symbol}{YYMM}）——新浪对已交割合约仍返回分钟数据。

    每个合约约覆盖 1 个月的分钟线（1023 根 5m），逐月拼接即可得到长历史。
    """
    now = datetime.now()
    codes: list[str] = []
    year, month = now.year % 100, now.month
    for _ in range(months):
        codes.append(f"{symbol}{year:02d}{month:02d}")
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return codes


def fetch_minute_deep(symbol: str, period: str, months: int = 24) -> pd.DataFrame | None:
    """多合约月份拼接的分钟历史（免费源能拿到的最长时间序列）。

    注意：不同合约间价格存在跳空（未做复权）——回测建议按合约段使用，
    或在上层做比例复权；本函数只负责拼接去重。
    """
    import akshare as ak

    frames: list[pd.DataFrame] = []
    for code in _contract_codes(symbol, months):
        try:
            df = ak.futures_zh_minute_sina(symbol=code, period=period)
        except Exception:  # noqa: BLE001 该月份合约不存在（新浪返回空/报错）
            continue
        if df is None or df.empty:
            continue
        df = df.rename(columns={"datetime": "ts", "date": "ts"}).copy()
        df["symbol"] = symbol
        df["interval_minutes"] = int(period)
        keep = ["symbol", "interval_minutes", "ts", "open", "high", "low", "close", "volume", "hold"]
        frames.append(df[[c for c in keep if c in df.columns]].rename(columns={"hold": "open_interest"}))
    if not frames:
        return None
    merged = pd.concat(frames, ignore_index=True)
    merged["ts"] = pd.to_datetime(merged["ts"])
    merged = merged.drop_duplicates(subset=["ts"], keep="last").sort_values("ts").reset_index(drop=True)
    return merged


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
        except Exception as exc:  # noqa: BLE001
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
