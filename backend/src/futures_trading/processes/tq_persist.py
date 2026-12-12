"""tq_stream bar 去重与落盘队列：完成/forming 行选择、批量入队。

从 ``tq_stream`` 抽出，保持原样迁移（零行为变化）：

- ``_collect_persist_rows``：按水位选出需要发布/落盘的 kline 行并标记 final；
  F-89 完成 bar 与 forming bar 使用独立去重键；
- ``_queue_persist_bars``：provisional/partial 默认只展示，tick session 末根
  是唯一允许落盘的例外；
- ``_collect_forming_bars``/``_recent_session_end``：秒级 forming 与收盘
  末根窗口判定。

日志名沿用 ``tq_stream``：既有巡检/测试按该 logger 过滤（不得改渠道）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from futures_trading.common.market_data_dto import Bar
from futures_trading.processes.tick_final import _is_session_last_bar
from futures_trading.processes.tq_bar_format import _to_beijing
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    trading_segments,
)
from futures_trading.trading.infrastructure.market_data.bar_aggregator import (
    BarAggregator,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_SOURCE_TICK,
)

logger = logging.getLogger("tq_stream")

# 收盘末根 tick flush 探测窗口：session 结束后仍在窗口内检查（幂等守卫防重复）。
# 主循环唤醒 5s（tick forming 时 1s），窗口只需覆盖一次循环抖动。
SESSION_FLUSH_GRACE = timedelta(minutes=5)


def _collect_forming_bars(
    aggregators: dict[str, BarAggregator],
    last_final_dt: dict[str, datetime],
    last_signature: dict[str, tuple[Any, ...]],
) -> list[tuple[str, Bar]]:
    """每个循环节拍选出可发布的 1m forming bar（final=False，不落盘）。

    - 已 final 的分钟（``bar.ts <= TQ final 水位``）不再发 forming，防止迟到
      tick 用未定稿 OHLCV 覆盖前端最后一根；
    - 内容未变化的 forming 不重复发布（休市/无成交时避免 86 品种每秒刷屏）。
      每轮最多一次，变化即发，满足页面秒级刷新。
    """
    result: list[tuple[str, Bar]] = []
    for symbol, aggregator in aggregators.items():
        bar = aggregator.snapshot()
        if bar is None:
            continue
        final_ts = last_final_dt.get(symbol)
        if final_ts is not None and bar.ts <= final_ts:
            continue
        signature = (
            bar.ts,
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            bar.volume,
            bar.open_interest,
        )
        if last_signature.get(symbol) == signature:
            continue
        last_signature[symbol] = signature
        result.append((symbol, bar))
    return result


def _row_mapping(frame: Any, position: int) -> dict[str, Any]:
    """按行逐列取标量（避免行 Series 把纳秒纪元 datetime 提升为 float64）。

    pandas 行 Series 会跨 dtype 向上转型：datetime(int64 纳秒) 与 OHLCV(float)
    合并成整行 float64，纳秒纪元变成 1.79e18（ulp≈256ns），`_to_beijing` 会
    带 ns 级偏移，使同一分钟出现两个 ts（forming 整分钟 vs final 带偏移），
    策略/前端可能把同一根 K 线当成两根。逐列 .iloc 保持原始 dtype。
    """
    return {column: frame[column].iloc[position] for column in frame.columns}


def _is_new_bar(seen: dict[tuple[str, str], str], key: tuple[str, str], ts: str) -> bool:
    """同一 key 的同一 ts 只处理一次（完成 bar / forming bar 各用独立字典）。"""
    if seen.get(key) == ts:
        return False
    seen[key] = ts
    return True


def _recent_session_end(symbol: str, now: datetime, grace: timedelta = SESSION_FLUSH_GRACE) -> datetime | None:
    """now 之前 grace 窗口内刚结束的 session 段结束时刻（无则 None）。

    多取未来 1 分钟再过滤 `end <= now`，避免 trading_segments 把区间末端
    裁剪成“伪结束时刻”（如 11:29:30 不应把 11:29:30 当收盘）。
    """
    low = now - grace
    ends = [hi for _lo, hi in trading_segments(symbol, low, now + timedelta(minutes=1)) if low <= hi <= now]
    return max(ends) if ends else None


def _queue_persist_bars(
    pending: dict[tuple[str, str, str], list[Bar]],
    symbol: str,
    interval: str,
    bars: list[Bar],
    *,
    source: str | None = None,
    allow_provisional_tick: bool = False,
) -> int:
    """把 bar 加入落盘队列；默认 provisional/partial 只展示，不写 Parquet。

    tick 末根（2026-12-11）：``source=tick`` 的 session 末根是**唯一**允许落盘
    的 provisional 终态。只有调用方显式传 ``allow_provisional_tick=True``
    且 ``source="tick"`` 时才放行；TQ/CTP 的 provisional、day partial
    forming 仍一律拒绝。tick 自身写入使用 skip_existing，不覆盖任何已有行。
    缺失的 TQ final 由 backfill/maintenance 补齐，页面继续消费 Redis 里的
    provisional 展示。``source``（CTP-B）随批落盘，同一 (symbol, interval)
    的不同来源不会合并成一批（避免把 ctp 行写成 tq 来源）。返回入队根数。
    """
    tick_source = source == BAR_SOURCE_TICK
    persistable = [
        bar
        for bar in bars
        if bar.final and not bar.partial and (not bar.provisional or (allow_provisional_tick and tick_source))
    ]
    if not persistable:
        return 0
    pending.setdefault((symbol, interval, source or ""), []).extend(persistable)
    return len(persistable)


def _collect_persist_rows(
    kl: Any,
    *,
    force: bool,
    last_closed_ts: dict[tuple[str, str], str],
    last_forming_ts: dict[tuple[str, str], str],
    key: tuple[str, str],
    last_final_ts: dict[tuple[str, str], str] | None = None,
    now: datetime | None = None,
    minutes: int = 0,
    emit_forming: bool = True,
) -> list[tuple[Any, bool]]:
    """选出本次循环需要发布/落盘的 kline 行，并标记是否为 final。

    F-89：完成 bar 与 forming bar 使用独立去重键——forming bar 写入后，
    下一根完成 bar 仍会被判定为新 ts 并落盘最终 OHLCV；若两者共用一个
    去重键，完成 bar 会被误判为已写而永久跳过。

    F-82：返回 ``(row, final)``。完成 bar 一律 final=True；forming bar
    final=False。收盘末根不会等来“下一根”触发，额外用 ``now`` 判断
    ``bar.ts + interval <= now``：已过结束时刻且该 ts 尚未发布过 final 时，
    在 30s force 周期把它作为 final 发布一次（不依赖精确 session 表）。

    ``emit_forming=False``（ATS_TICK_FORMING 开启时的 1m）：不产出 forming
    行，forming 改由 quote→BarAggregator 每秒发布；final 仍以 TQ kline 为准，
    避免 aggregator 与 TQ 对同一根各写一份 final。

    pause/resume 会重建 kline 序列，但 `last_closed_ts` 保留旧水位；此处按
    水位补写所有未处理完成 bar（append_bars skip_existing 只补空白 ts），
    避免 pause 跨过多个 bar 周期后中间 bar 永久缺失。
    """
    import pandas as pd

    if last_final_ts is None:
        last_final_ts = {}
    rows: list[tuple[Any, bool]] = []
    if len(kl) < 2:
        return rows
    closed = kl.iloc[:-1]
    closed_ts = closed["datetime"]
    watermark = last_closed_ts.get(key)
    if watermark is None:
        # 首次订阅只落最后一根完成 bar，不回补整段历史
        pending = closed.tail(1)
    elif str(closed_ts.iloc[-1]) == watermark:
        pending = closed.iloc[0:0]
    else:
        # 统一成时间戳比较：同时接受 tqsdk 纳秒纪元、历史 float 水位与 datetime64
        if watermark.isdigit():
            watermark_ts = pd.Timestamp(int(watermark))
        else:
            try:
                watermark_ts = pd.Timestamp(float(watermark))
            except ValueError:
                watermark_ts = pd.Timestamp(watermark)
        pending = closed[pd.to_datetime(closed_ts) > watermark_ts]
    if not pending.empty:
        # 从列取标量，避免行 Series 跨 dtype 向上转型把纳秒纪元变成科学计数
        last_closed = str(pending["datetime"].iloc[-1])
        last_closed_ts[key] = last_closed
        last_final_ts[key] = last_closed
        # 已完成的 bar 值不再变化，全部是 final。
        rows.extend((_row_mapping(pending, i), True) for i in range(len(pending)))
    if force:
        # 同样从列取标量，保证 forming 水位格式稳定（不受行 Series 转型影响）
        ts_last = str(kl["datetime"].iloc[-1])
        if last_final_ts.get(key) == ts_last:
            return rows
        last_row = _row_mapping(kl, len(kl) - 1)
        if now is not None and _bar_is_finished(key[0], last_row, minutes, now):
            # 收盘末根/段末：已过 bar 结束时刻且结束时刻是精确 session 段末，
            # 但 tqsdk 尚未滚动出下一根——此时 OHLCV 已定稿，发布 final 一次。
            last_final_ts[key] = ts_last
            rows.append((last_row, True))
        elif emit_forming and _is_new_bar(last_forming_ts, key, ts_last):
            rows.append((last_row, False))
    return rows


def _bar_is_finished(symbol: str, row: Any, minutes: int, now: datetime) -> bool:
    """bar 是否已到精确 session 段结束时刻（收盘/午休/小节休息）。

    只使用 `trading_sessions` 的精确时段表判定 bar 的结束时刻是否恰好是
    所在交易段的结束；仅凭 `now >= ts + interval` 会在 tqsdk 断线/停更时
    把中间根误标为 final。未知品种/非交易时段返回 False（宁可该根不决策）。
    """
    if minutes <= 0:
        return False
    bar_ts = _to_beijing(row.get("datetime")).to_pydatetime()
    closed_at = bar_ts + timedelta(minutes=minutes)
    if now < closed_at:
        return False
    return _is_session_last_bar(symbol, bar_ts, minutes)
