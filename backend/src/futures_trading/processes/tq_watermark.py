"""tq_stream 启动水位与 seed：Parquet 1m 水位恢复、本地当日窗口打底。

从 ``tq_stream`` 抽出，保持原样迁移（零行为变化）：

- ``_load_watermarks``/``_watermark_for``：从 Parquet 1m max ts 恢复启动水位
  （故意回退一个周期，让最后一根重新进入 pending）；
- ``_local_day_seed_bars``：本地当前交易日完整 1m 窗口（日盘重启 day 不失真）；
- ``_merge_seed_bars``/``_seed_writable_bars``：本地窗口 + TQ 200 根合并，
  只允许来源纯 TQ 的派生桶落盘（跨源/legacy 不猜）。

日志名沿用 ``tq_stream``：既有巡检/测试按该 logger 过滤（不得改渠道）。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from futures_trading.common.beijing_time import CST
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.trading_calendar import TradingCalendarError
from futures_trading.processes.tq_bar_format import INTERVAL_SECONDS
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    bucket_start,
    day_window,
    trading_day_start,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_SOURCE_LEGACY,
    BAR_SOURCE_TICK,
    df_to_bars,
    latest_ts,
    load_bars_range,
    normalize_bar_source,
)

logger = logging.getLogger("tq_stream")


def _watermark_from_parquet(ts: datetime) -> str:
    """Parquet 北京 naive ts → TQ kline 原始水位坐标（UTC 纳秒纪元字符串）。

    `_collect_persist_rows` 的水位与 TQ kline 的 datetime 列同坐标系
    （tqsdk 纳秒纪元 = UTC），而 Parquet 落盘的是 `_to_beijing` 后的北京
    时间；两者差 8 小时，必须逆变换回去。否则启动水位（北京时间）会把
    所有新 bar 都判成“已处理”，重启补缺口完全失效。
    """
    import pandas as pd

    stamp = pd.Timestamp(ts)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize(CST.key)
    return str(stamp.tz_convert("UTC").value)


def _watermark_for(symbol: str, interval: str) -> str | None:
    """单个 (symbol, interval) 的启动水位（无历史返回 None）。"""
    ts = latest_ts(symbol, interval)
    if ts is None:
        return None
    # 故意回退一个周期：让 Parquet 最后一根重新进入 pending，由 TQ kline
    # 定稿值重新发布。落盘用 skip_existing：磁盘已有 ts 一律保留（官方 K
    # 优先），不再用实时值覆盖；旧版 forming 遗留需 backfill 修复。
    rewind = timedelta(seconds=INTERVAL_SECONDS[interval])
    return _watermark_from_parquet(ts - rewind)


def _load_watermarks(klines: dict[tuple[str, str], Any]) -> dict[tuple[str, str], str]:
    """从 Parquet 每个 (symbol, interval) 的 max ts 初始化完成 bar 水位。

    只恢复 ``last_closed_ts``，不设 ``last_final_ts``：Parquet 最后一根可能
    来自旧版实时路径的 forming 写入，若把它当 final 水位，TQ kline 同一根
    将永久补不上定稿值。为此水位**故意回退一个周期**，让最后一根重新进入
    pending 重新发布；**落盘 skip_existing 保留磁盘已有行**（不覆盖
    官方 K），旧版 forming 遗留由 backfill 修复。

    首次启动无历史（文件缺失/空）的 key 不设水位，保持“只写最后一根完成
    bar”的现状；有历史的 key 按水位补写 pause/重启缺口。
    """
    watermarks: dict[tuple[str, str], str] = {}
    for symbol, interval in klines:
        watermark = _watermark_for(symbol, interval)
        if watermark is not None:
            watermarks[(symbol, interval)] = watermark
    return watermarks


def _local_day_seed_bars(symbol: str, *, now: datetime | None = None) -> list[tuple[Bar, str]]:
    """本地 1m Parquet 中当前交易日窗口的已完成 1m（启动聚合 seed 用）。

    返回 ``(bar, source)``：source 来自 Parquet ``source`` 列（旧文件缺列/
    NaN/未知值按 ``legacy``），用于判断 seed 派生桶是否可安全落盘。CTP-B
    起本地 1m 可能含 CTP 行，seed 派生桶不得跨源。

    为什么需要：TQ 单序列只有 ``TQ_KLINE_LENGTH=200`` 根（约 3.3 小时交易
    分钟），日盘重启（如 09:00）时序列起点在前一夜盘 22:xx，缺 21:00 首根
    → day 桶 open/high/volume 失真。本地 1m 由 TQ final 落盘，包含当日完整
    窗口；启动时优先用它填 day 桶，TQ 200 根只覆盖同 ts 并补尾部。

    只读 ``[day_window_start, min(day_window_end, now))`` 区间（pyarrow
    row group 下推），不整份反序列化 1m 主历史。交易日历不可用/未知品种
    session 返回空（fail-closed 到 TQ 序列，day 会按 partial 展示而不是
    伪装完整）。
    """
    moment = now or datetime.now()
    try:
        target = trading_day_start(moment)
        window = day_window(symbol, target)
    except TradingCalendarError as exc:
        logger.warning("%s: 交易日历不可用，跳过本地 day seed：%s", symbol, exc)
        return []
    if window is None:
        return []
    start, end = window[0], min(window[1], moment)
    if end <= start:
        return []
    frame = load_bars_range(symbol, "1m", start, end)
    if frame is None or frame.empty:
        return []
    frame = frame.sort_values("ts")
    if "source" in frame.columns:
        sources = [normalize_bar_source(value) for value in frame["source"].tolist()]
    else:
        sources = [BAR_SOURCE_LEGACY] * len(frame)
    try:
        bars = df_to_bars(frame, symbol=symbol, interval_minutes=1)
    except (TypeError, ValueError) as exc:
        logger.warning("%s: 本地 1m seed 解析失败：%s", symbol, str(exc)[:120])
        return []
    # 脏行（非本窗口 ts/NaT）不得混入 day 桶；tick provisional 末根不是
    # 定稿历史，不得作为启动 seed（避免 day open/high/volume 被暂定值污染）。
    return [
        (bar, source)
        for bar, source in zip(bars, sources, strict=True)
        if start <= bar.ts < end and source != BAR_SOURCE_TICK
    ]


def _merge_seed_bars(local: list[tuple[Bar, str]], tq: list[Bar]) -> list[tuple[Bar, str]]:
    """合并启动 seed 1m：本地完整当日窗口打底，TQ 200 根覆盖同 ts 并补尾部。

    两者同 ts 以 TQ 最新值为准（source 标 ``tq``）；本地独有的窗口首根保留
    原 source（旧文件为 ``legacy``）——这正是 day open/high/volume 正确的
    关键。调用方据此拒绝把跨源/来源不可判定的桶写入 Parquet。
    """
    merged: dict[datetime, tuple[Bar, str]] = {bar.ts: (bar, source) for bar, source in local}
    for bar in tq:
        merged[bar.ts] = (bar, "tq")
    return [merged[ts] for ts in sorted(merged)]


def _seed_bucket_sources(bar: Bar, entries: Sequence[tuple[Bar, str]]) -> set[str]:
    """seed 派生桶涉及的 1m 来源集合；无法判定时返回空集（调用方不写）。

    day 用 ``bucket_start`` 的交易日归属（夜盘归次一交易日），分钟周期用
    自然左对齐；与 ``MultiIntervalAggregator`` 分桶口径一致。
    """
    sources: set[str] = set()
    for item, source in entries:
        try:
            in_bucket = bucket_start(item.ts, bar.interval_minutes) == bar.ts
        except (TradingCalendarError, ValueError):
            return set()
        if in_bucket:
            sources.add(source)
    return sources


def _seed_writable_bars(bars: Sequence[Bar], entries: Sequence[tuple[Bar, str]]) -> list[Bar]:
    """seed 派生桶中可安全落盘的桶：1m 来源集合必须恰好是 ``{"tq"}``。

    CTP/legacy/跨源或无法判定的桶一律不写（留 gap 给 backfill/build），
    避免生成 ``source=NULL`` 或 CTP+TQ 混合桶。
    """
    return [bar for bar in bars if _seed_bucket_sources(bar, entries) == {"tq"}]
