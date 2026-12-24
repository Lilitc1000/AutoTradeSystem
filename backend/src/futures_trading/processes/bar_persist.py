"""行情 bar 落盘事件辅助（canonical 定稿覆盖 tick、tick 末根落盘）。

tq_stream 的行情主循环只做编排；本模块集中“落盘 + 事件 + derived_dirty”
细节，避免主循环继续膨胀：

- ``append_canonical_bars``：TQ/CTP 定稿同 ts 可覆盖 ``source=tick`` 行
  （``overwrite_sources={tick,tdx,legacy}``；CTP 不被覆盖），其余来源保持
  skip_existing；覆盖后写 derived_dirty（1m 触发全派生重建，day 不写）。
- ``persist_tick_bar``：session 末根 tick 以 ``source=tick`` 落盘，自身
  skip_existing，不覆盖任何已有行；失败回调供上层发事件。
- ``publish_bar_persist_failed``：落盘失败事件（不静默）。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_SOURCE_TICK,
    BAR_SOURCE_TQ,
    BAR_TQ_OVERWRITE,
    append_bars,
)

Publish = Callable[[str, dict[str, Any]], None]
MarkDirty = Callable[..., None]


def publish_bar_persist_failed(
    publish: Publish,
    symbol: str,
    interval: str,
    source: str,
    message: str,
) -> None:
    """发布落盘失败事件（append_bars 已记录 ERROR 日志）。"""
    publish(
        "md.bar.persist_failed",
        {
            "event": "BAR_PERSIST_FAILED",
            "symbol": symbol,
            "interval": interval,
            "source": source or None,
            "reason": message[:200],
            "detected_at": datetime.now().isoformat(),
        },
    )


def persist_tick_bar(bar: Bar, interval: str, *, on_error: Callable[[str], None]) -> int:
    """tick provisional 终态落盘（source=tick，skip_existing 不覆盖任何行）。"""
    return append_bars(
        [bar],
        bar.symbol,
        interval,
        skip_existing=True,
        source=BAR_SOURCE_TICK,
        on_error=on_error,
    )


def append_canonical_bars(
    bars: list[Bar],
    symbol: str,
    interval: str,
    source: str,
    *,
    publish: Publish,
    mark_derived_dirty: MarkDirty,
) -> int:
    """落盘 canonical 定稿；TQ 可覆盖 tick/tdx/legacy，CTP 仅覆盖 tick。

    来源优先级 ctp > tq > tdx > legacy；TQ 定稿同 ts 覆盖旧 tdx/legacy/tick
    以避免 TDX 先写锁死真实 TQ 行；ctp 不被 TQ 覆盖。覆盖与跳过都发事件；
    覆盖后按 interval 写 dirty（``1m`` 触发全派生，day 不在修复链不写）。
    tick 自身（source=tick）不带 overwrite。
    """
    if source == BAR_SOURCE_TQ:
        # TQ 是实时/回补权威：同 ts 的 tdx/legacy/tick 均让位于 TQ 定稿；
        # ctp 不在集合内，保持 CTP 更高优先级；tick 自身不覆盖任何来源。
        overwrite_sources = BAR_TQ_OVERWRITE
    elif source and source != BAR_SOURCE_TICK:
        overwrite_sources = frozenset({BAR_SOURCE_TICK})
    else:
        overwrite_sources = frozenset()

    def on_skipped(stamps: list[datetime]) -> None:
        publish(
            "md.bar.persist_skipped_existing",
            {
                "event": "BAR_PERSIST_SKIPPED_EXISTING",
                "symbol": symbol,
                "interval": interval,
                "source": source or None,
                "skipped": [stamp.isoformat() for stamp in stamps],
                "count": len(stamps),
                "detected_at": datetime.now().isoformat(),
            },
        )

    def on_overwrote(stamps: list[datetime]) -> None:
        publish(
            "md.bar.tick_overwritten",
            {
                "event": "BAR_TICK_OVERWRITTEN",
                "symbol": symbol,
                "interval": interval,
                "source": source or None,
                "overwritten": [stamp.isoformat() for stamp in stamps],
                "count": len(stamps),
                "detected_at": datetime.now().isoformat(),
            },
        )
        if interval == "day":
            return
        for stamp in stamps:
            mark_derived_dirty(symbol, interval, stamp, reason="tick_overwritten")

    def on_error(message: str) -> None:
        publish_bar_persist_failed(publish, symbol, interval, source, message)

    return append_bars(
        bars,
        symbol,
        interval,
        skip_existing=True,
        source=source or None,
        overwrite_sources=overwrite_sources,
        on_skipped=on_skipped,
        on_overwrote=on_overwrote,
        on_error=on_error,
    )


__all__ = [
    "append_canonical_bars",
    "persist_tick_bar",
    "publish_bar_persist_failed",
]
