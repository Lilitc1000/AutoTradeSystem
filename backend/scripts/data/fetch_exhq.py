#!/usr/bin/env python3
"""通达信扩展行情(ExHq)取数——定时任务主数据源（2026-10-27 起替代 tqsdk）。

协议背景（服务器情报来自 github.com/injoyai/tdx，2026-10 实测可用）：
- 扩展行情是独立服务（端口 7727），服务器取自通达信客户端 connect.cfg [DSHOST]
  段；pytdx/mootdx 自带列表已过期，勿用
- 匿名协议（无登录、无账号并发限制、无会话品种配额）——tqsdk 免费源的
  限流/挂死问题天然规避
- 市场号与本地 .lc1/.day 文件同构：28=郑商所 29=大商所 30=上期所（含上期能源
  与集运指数）47=中金所 66=广期所；请求代码 = 品种大写 + L8（主力连续），
  落盘 contract 标签统一小写（如 rbl8，F-105）
- 分钟戳为 END 时刻（15:00）→ normalize_tdx_time 归一为 tqsdk START 约定
- 分钟 bar 自带 position 持仓量（本地 .lc1 没有）与 trade 成交量
- 无 JR/LR/PM/RI/WH（稻谷麦类，市场几乎无成交）——这 5 个无任何 TDX 来源

用法示例：
  python3 scripts/data/fetch_exhq.py --symbols jd,al --intervals 1m,day --only-today
"""

import argparse
import contextlib
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import import_tdx  # noqa: E402  (normalize_tdx_time / save_bars_atomic 复用)

from futures_trading.common.instrument_registry import get_instrument  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import (  # noqa: E402
    BAR_COLUMNS,
    DATA_ROOT,
    load_bars_df,
)

EX_MARKET = {"SHFE": 30, "INE": 30, "DCE": 29, "CZCE": 28, "CFFEX": 47, "GFEX": 66}
EX_HOSTS = [
    "116.205.143.214",  # 广州双线1（injoyai/tdx 实测首选）
    "124.71.223.19",    # 广州双线2
    "113.45.175.47",    # 广州双线4
    "175.24.47.69",     # 上海双线7
    "112.74.214.43",    # 北京双线1
]
CATEGORY = {"1m": 8, "day": 4}  # ExHq K 线类型（实测 8=1 分钟、4=日线）
PAGE = 50  # 服务端单次上限（2026-10-29 实测收紧：80 返回空、50 正常；原 700 已失效）
# 单交易日分钟 bar 上限：金银/原油夜盘 21:00–02:30 约 555 根、铜铝等约 465 根。
# --only-today 时若仍按调用方 max_bars（如 400）截断，会丢掉最早一段夜盘（F-91）。
ONLY_TODAY_MIN_BARS = 600


def _fetch_bars_paged(api, category: int, market: int, code: str, max_bars: int) -> list | None:
    """分页拉取：start=0 为最新一页，向后翻页拼接，直到取满或取尽。"""
    all_bars: list = []
    start = 0
    while len(all_bars) < max_bars:
        bars = api.get_instrument_bars(category, market, code, start, PAGE)
        if not bars:
            break
        all_bars = list(bars) + all_bars  # 新页在前
        start += len(bars)
        if len(bars) < PAGE:
            break  # 取尽
    # TDX 返回升序（旧→新）——取最新 max_bars 根（[:max_bars] 会拿到最旧的！）
    return all_bars[-max_bars:] if all_bars else None

# ExHq 无行情的品种（稻谷麦类，市场几乎无成交；历史上由 tqsdk 提供）
NO_SOURCE = {"JR", "LR", "PM", "RI", "WH"}


def connect():
    """按序尝试服务器，返回已连接的 TdxExHq_API。"""
    from pytdx.exhq import TdxExHq_API

    last: Exception | None = None
    for host in EX_HOSTS:
        try:
            api = TdxExHq_API()
            if api.connect(ip=host, port=7727, time_out=10):
                print(f"[连接] {host}:7727", flush=True)
                return api
        except Exception as exc:  # noqa: BLE001 换下一个服务器
            last = exc
    raise ConnectionError(f"ExHq 全部服务器不可达: {last}")


def _latest_trading_day_start(ts: pd.Series) -> pd.Timestamp:
    """最新 bar 所属交易日的窗口起点（夜盘 21:00 起归属次一交易日）。

    normalize_tdx_time 已把夜盘移回自然时间（周五夜盘 = 周五 21:00），
    故窗口起点 = 前一交易日 21:00，结束点由 tail(effective_max) 自然截断。
    仅按自然日零点过滤会丢掉前一晚夜盘（F-91）；跳过周末避免周一漏周五夜盘。
    """
    latest = pd.to_datetime(ts).max()
    trade_day = latest.normalize()
    if latest.hour >= 21:  # 21:00 后的夜盘属于次一交易日
        trade_day += pd.Timedelta(days=1)
    while trade_day.weekday() >= 5:  # 周五夜盘 → 周一
        trade_day += pd.Timedelta(days=1)
    prev = trade_day - pd.Timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= pd.Timedelta(days=1)
    return prev + pd.Timedelta(hours=21)


def fetch_one(
    api,
    symbol: str,
    interval: str,
    only_today: bool,
    max_bars: int,
    suffix: str = "L8",
) -> pd.DataFrame | None:
    """取单品种单周期的 L8/L7 连续序列，返回归一化后的 ATS 标准列。"""
    inst = get_instrument(symbol)
    market = EX_MARKET.get(inst.exchange.value)
    if market is None:
        return None
    code = symbol.upper() + suffix
    # 分钟线 --only-today 必须覆盖整个交易日（含最早夜盘），不能被较小 max_bars
    # 在分页取数阶段就截掉（F-91）；日线无此问题，保持调用方口径。
    effective_max = max(max_bars, ONLY_TODAY_MIN_BARS) if only_today and interval != "day" else max_bars
    bars = _fetch_bars_paged(api, CATEGORY[interval], market, code, effective_max)
    if not bars:
        return None
    df = pd.DataFrame(bars)
    df["ts"] = pd.to_datetime(
        df[["year", "month", "day", "hour", "minute"]].rename(
            columns={"year": "year", "month": "month", "day": "day", "hour": "hour", "minute": "minute"}
        )
    )
    df["symbol"] = symbol
    df["interval_minutes"] = 1440 if interval == "day" else 1
    # 写入侧统一小写（F-105）：RB2701→rb2701、RBL8→rbl8；L8/L7 仍不是可交易真实合约。
    df["contract"] = (symbol + suffix).lower()
    df = df.rename(columns={"trade": "volume", "position": "open_interest"})
    if interval == "day":
        # 日线不做 END→START 偏移：ExHq 日线的 datetime 是 15:00（收盘时刻），
        # 若按分钟规则 -1 分钟会变成 14:59 → 与 tqsdk 日线（00:00）重复成两条
        df["ts"] = df["ts"].dt.normalize()
        df = df.drop_duplicates(subset=["ts"], keep="last").sort_values("ts")
    else:
        # 时间约定归一（与 TDX 本地导入一致）：夜盘移回前一交易日自然日 + END→START 戳
        calendar = sorted(df["ts"].dt.normalize().dt.date.unique())
        df = import_tdx.normalize_tdx_time(df, calendar)
    if only_today and not df.empty:
        if interval == "day":
            # 日线按自然日 normalize（无夜盘归属问题，保持既有行为）
            df = df[df["ts"] >= df["ts"].max().normalize()]
        else:
            # 分钟线按交易日窗口：含前一自然日 21:00 起夜盘（F-91）
            df = df[df["ts"] >= _latest_trading_day_start(df["ts"])]
    if df.empty:
        return None
    df = df.sort_values("ts").tail(effective_max)
    return df.reset_index(drop=True)


def _secondary_path(symbol: str, interval: str) -> Path:
    return DATA_ROOT / "bars_l7" / interval / f"{symbol}.parquet"


def _save_secondary(df: pd.DataFrame, symbol: str, interval: str) -> None:
    path = _secondary_path(symbol, interval)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    for col in BAR_COLUMNS:
        if col not in out.columns:
            out[col] = None
    out = out[BAR_COLUMNS]
    tmp = path.with_name(path.name + ".tmp")
    out.to_parquet(tmp, index=False)
    import os

    os.replace(tmp, path)


def merge_save(
    df: pd.DataFrame,
    symbol: str,
    interval: str,
    replace: bool,
    suffix: str = "L8",
) -> None:
    """与现有数据合并（TQSDK 真主力行保留，TDX 缺失处补齐；replace 则整段覆盖）。"""
    if suffix == "L7":
        path = _secondary_path(symbol, interval)
        old = pd.read_parquet(path) if path.exists() else None
        if old is not None and not old.empty and not replace:
            old = old.copy()
            old["ts"] = pd.to_datetime(old["ts"])
            df = (
                pd.concat([old, df], ignore_index=True)
                .drop_duplicates(subset=["ts"], keep="last")
                .sort_values("ts")
                .reset_index(drop=True)
            )
        _save_secondary(df, symbol, interval)
        return
    if not replace:
        old = load_bars_df(symbol, interval)
        if old is not None and not old.empty:
            old = old.copy()
            old["ts"] = pd.to_datetime(old["ts"])
            df = (
                pd.concat([old, df], ignore_index=True)
                .drop_duplicates(subset=["ts"], keep="last")  # 新拉取（ExHq）优先
                .sort_values("ts")
                .reset_index(drop=True)
            )
    import_tdx.save_bars_atomic(df, symbol, interval)


def main() -> int:
    parser = argparse.ArgumentParser(description="通达信扩展行情取数（匿名，主力连续 L8）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种；缺省=全部注册品种")
    parser.add_argument("--intervals", default="1m,day")
    parser.add_argument(
        "--max-bars", type=int, default=700, help="最多根数；分钟线 --only-today 时下限 600"
    )
    parser.add_argument("--only-today", action="store_true", help="仅保留最新交易日")
    parser.add_argument("--replace", action="store_true", help="整段覆盖（默认与现有数据合并）")
    parser.add_argument("--with-secondary", action="store_true", help="同时抓取次主连 L7 到 data/bars_l7")
    args = parser.parse_args()

    from futures_trading.common.instrument_registry import known_symbols

    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()
    intervals = [i for i in args.intervals.split(",") if i in CATEGORY]
    # ExHq 无行情的品种直接跳过（稻谷麦类）
    no_source = [s for s in symbols if s.upper() in NO_SOURCE]
    symbols = [s for s in symbols if s.upper() not in NO_SOURCE]
    if no_source:
        print(f"[无源] 跳过 ExHq 无行情品种: {','.join(no_source)}", flush=True)

    api = connect()
    ok = 0
    misses: list[str] = []
    consec = 0
    breaker = False
    try:
        for symbol in symbols:
            for interval in intervals:
                suffixes = ("L8", "L7") if args.with_secondary else ("L8",)
                for suffix in suffixes:
                    try:
                        df = fetch_one(
                            api, symbol, interval, args.only_today, args.max_bars, suffix
                        )
                    except Exception as exc:  # noqa: BLE001 单序列失败跳过
                        print(f"  [失败] {symbol} {suffix} {interval}: {str(exc)[:60]}", flush=True)
                        df = None
                    if df is None:
                        misses.append(f"{symbol} {suffix} {interval}")
                        consec += 1
                        if consec >= 8:
                            print(f"[熔断] 连续 {consec} 个序列失败，中止（{symbol} 之后）", flush=True)
                            breaker = True
                            break
                        continue
                    consec = 0
                    merge_save(df, symbol, interval, args.replace, suffix)
                    ok += 1
                    print(
                        f"  [进度 {ok}] {symbol} {suffix} {interval}"
                        f" {len(df)} 根 {df['ts'].min()} ~ {df['ts'].max()}",
                        flush=True,
                    )
            if breaker:
                break
    finally:
        with contextlib.suppress(Exception):
            api.close()

    print(f"[完成] ExHq 写入 {ok} 个组合，未取到 {len(misses)} 个", flush=True)
    if misses:
        print("  未取到: " + ", ".join(misses), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
