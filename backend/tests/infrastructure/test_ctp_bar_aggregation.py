"""CTP-A：CTP tick → 1m/多周期聚合的纯逻辑测试（不跑真实 CTP）。

覆盖：1m OHLCV/量/OI、首 tick/间隔/覆盖守卫、段末 flush、午休不混桶、
集合竞价过滤、缺分钟 data_gap、换月合约隔离、1m partial 不派生、
day 缺首根 partial、重连 reset、零 tick 不产 final。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from futures_trading.common.market_data_dto import Bar, Tick
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.infrastructure.ctp.ctp_bar_aggregation import (
    CtpMinuteAggregator,
    CtpSymbolBarAggregator,
)


def _at(day: str, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:{second:02d}")


def _tick(
    ts: datetime,
    price: float,
    volume: int,
    *,
    oi: int = 1000,
    symbol: str = "rb",
) -> Tick:
    return Tick(
        symbol=symbol,
        ts=ts,
        last_price=Price(Decimal(str(price))),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal(oi)),
    )


def _events_of(events: list[Bar], minutes: int) -> list[Bar]:
    return [bar for bar in events if bar.interval_minutes == minutes]


def _feed_minutes(
    agg: CtpSymbolBarAggregator,
    start: datetime,
    count: int,
    *,
    contract: str = "rb2701",
    base: float = 3500,
) -> list[Bar]:
    """每分钟喂 2 笔 tick（0s/30s），返回全部事件 bar。"""
    bars: list[Bar] = []
    for index in range(count):
        ts = start + timedelta(minutes=index)
        for offset, price in ((0, base + index), (30, base + index + 1)):
            events = agg.feed_tick(
                _tick(ts + timedelta(seconds=offset), price, 100 + index * 10 + offset),
                contract,
                now=ts + timedelta(seconds=offset),
            )
            bars.extend(event.bar for event in events)
    return bars


class TestCtpMinuteAggregator:
    def test_1m_ohlcv_volume_and_oi_are_from_same_contract(self) -> None:
        agg = CtpMinuteAggregator("rb", "rb2701")
        day = "2026-11-10"
        assert (
            agg.on_tick(_tick(_at(day, 9, 0, 0), 3500, 100, oi=1000)) is None
        )
        assert agg.on_tick(_tick(_at(day, 9, 0, 20), 3505, 120, oi=1010)) is None
        assert agg.on_tick(_tick(_at(day, 9, 0, 40), 3495, 130, oi=1005)) is None

        closed = agg.on_tick(_tick(_at(day, 9, 1, 0), 3498, 140, oi=1008))

        assert closed is not None
        bar = closed.bar
        assert bar.ts == _at(day, 9, 0)
        assert (bar.open, bar.high, bar.low, bar.close) == (
            Price(Decimal("3500")),
            Price(Decimal("3505")),
            Price(Decimal("3495")),
            Price(Decimal("3495")),
        )
        # volume 是周期内差值（末-首累计量），OI 是期末存量
        assert bar.volume == Quantity(Decimal("30"))
        assert bar.open_interest == Quantity(Decimal("1005"))
        assert bar.contract == "rb2701"
        assert bar.final is True and bar.partial is False
        assert closed.partial_reason == ""

    def test_first_tick_after_grace_marks_partial(self) -> None:
        agg = CtpMinuteAggregator("rb", "rb2701")
        day = "2026-11-10"
        assert agg.on_tick(_tick(_at(day, 9, 0, 6), 3500, 100)) is None
        closed = agg.on_tick(_tick(_at(day, 9, 1, 0), 3502, 110))

        assert closed is not None
        assert closed.bar.final is False and closed.bar.partial is True
        assert "first_tick" in closed.partial_reason

    def test_tick_gap_over_limit_marks_partial(self) -> None:
        agg = CtpMinuteAggregator("rb", "rb2701")
        day = "2026-11-10"
        assert agg.on_tick(_tick(_at(day, 9, 0, 0), 3500, 100)) is None
        assert agg.on_tick(_tick(_at(day, 9, 0, 40), 3501, 110)) is None
        closed = agg.on_tick(_tick(_at(day, 9, 1, 0), 3502, 120))

        assert closed is not None
        assert closed.bar.final is False and closed.bar.partial is True
        assert "gap" in closed.partial_reason

    def test_single_tick_coverage_marks_partial(self) -> None:
        agg = CtpMinuteAggregator("rb", "rb2701")
        day = "2026-11-10"
        assert agg.on_tick(_tick(_at(day, 9, 0, 0), 3500, 100)) is None
        closed = agg.on_tick(_tick(_at(day, 9, 1, 0), 3502, 110))

        assert closed is not None
        assert closed.bar.final is False
        assert "coverage" in closed.partial_reason

    def test_flush_due_closes_last_session_minute_once(self) -> None:
        agg = CtpMinuteAggregator("rb", "rb2701")
        day = "2026-11-10"
        agg.on_tick(_tick(_at(day, 14, 59, 0), 3500, 100))
        agg.on_tick(_tick(_at(day, 14, 59, 30), 3505, 120))

        closed = agg.flush_due(_at(day, 15, 0, 1))

        assert closed is not None
        assert closed.bar.ts == _at(day, 14, 59)
        assert closed.bar.final is True
        assert agg.flush_due(_at(day, 15, 0, 2)) is None

    def test_flush_due_without_any_tick_produces_no_final(self) -> None:
        """零 tick 不产 final：没有未闭合桶时 flush_due 直接返回 None。"""
        agg = CtpMinuteAggregator("rb", "rb2701")

        assert agg.flush_due(_at("2026-11-10", 15, 0, 1)) is None
        assert agg.open_bucket() is None
        assert agg.pop_gaps() == []

    def test_missing_minute_records_gap_without_fake_bar(self) -> None:
        agg = CtpMinuteAggregator("rb", "rb2701")
        day = "2026-11-10"
        agg.on_tick(_tick(_at(day, 9, 0, 0), 3500, 100))
        agg.on_tick(_tick(_at(day, 9, 0, 30), 3501, 110))
        # 09:01 完全无 tick；09:02 才恢复
        closed = agg.on_tick(_tick(_at(day, 9, 2, 0), 3502, 120))

        assert closed is not None and closed.bar.ts == _at(day, 9, 0)
        gaps = agg.pop_gaps()
        assert len(gaps) == 1
        assert gaps[0].missing_minutes == 1
        assert gaps[0].gap_start == _at(day, 9, 1)

    def test_lunch_break_does_not_merge_or_report_gap(self) -> None:
        agg = CtpMinuteAggregator("rb", "rb2701")
        day = "2026-11-10"
        agg.on_tick(_tick(_at(day, 10, 14, 0), 3500, 100))
        agg.on_tick(_tick(_at(day, 10, 14, 30), 3501, 110))
        closed = agg.on_tick(_tick(_at(day, 10, 30, 0), 3510, 130))

        assert closed is not None and closed.bar.ts == _at(day, 10, 14)
        # 10:15–10:29 本来无交易分钟，不是数据缺口
        assert agg.pop_gaps() == []

    def test_collection_auction_tick_is_ignored(self) -> None:
        agg = CtpMinuteAggregator("rb", "rb2701")
        assert agg.on_tick(_tick(_at("2026-11-10", 8, 59, 30), 3500, 100)) is None
        assert agg.on_tick(_tick(_at("2026-11-10", 9, 0, 0), 3500, 100)) is None
        assert agg.pop_gaps() == []


class TestCtpSymbolBarAggregator:
    def test_derived_15m_final_only_after_complete_1m_window(self) -> None:
        agg = CtpSymbolBarAggregator("rb")
        bars = _feed_minutes(agg, _at("2026-11-10", 9, 0), 15)
        # 09:15 第一笔 tick 闭合 09:14 后才定稿 15m 09:00 桶
        bars.extend(
            event.bar
            for event in agg.feed_tick(
                _tick(_at("2026-11-10", 9, 15, 0), 3520, 300), "rb2701"
            )
        )
        final = [bar for bar in bars if bar.final is True]
        fifteen = _events_of(final, 15)
        assert len(fifteen) == 1
        assert fifteen[0].ts == _at("2026-11-10", 9, 0)
        assert fifteen[0].final is True and fifteen[0].partial is False
        # 60m/4h/day 桶在 09:15 时缺后续分钟，不得 final
        assert not [bar for bar in final if bar.interval_minutes in (60, 240, 1440)]

    def test_partial_1m_is_not_used_for_derived_final(self) -> None:
        agg = CtpSymbolBarAggregator("rb")
        day = "2026-11-10"
        events = agg.feed_tick(_tick(_at(day, 9, 0, 6), 3500, 100), "rb2701")
        events += agg.feed_tick(_tick(_at(day, 9, 1, 0), 3502, 110), "rb2701")

        assert any(event.bar.final is False and event.bar.partial for event in events)
        assert [event.bar for event in events if event.bar.final is True] == []
        assert agg.pending_buckets() == []

    def test_day_forming_is_partial_when_first_bar_missing(self) -> None:
        agg = CtpSymbolBarAggregator("rb")
        # 启动晚于夜盘 21:00：日盘首笔只有 09:01，day 窗口首根缺失
        events = agg.feed_tick(_tick(_at("2026-11-10", 9, 1, 0), 3500, 100), "rb2701")

        day_events = [event.bar for event in events if event.bar.interval_minutes == 1440]
        assert len(day_events) == 1
        assert day_events[0].ts == _at("2026-11-10", 0, 0)
        assert day_events[0].final is False
        assert day_events[0].partial is True

    def test_night_session_day_forming_belongs_to_next_trading_day(self) -> None:
        agg = CtpSymbolBarAggregator("rb")
        # 2026-11-13 是周五：周五夜盘 21:00 归下一交易日（周一 11-16）
        events = agg.feed_tick(_tick(_at("2026-11-13", 21, 0, 0), 3500, 100), "rb2701")

        day_events = [event.bar for event in events if event.bar.interval_minutes == 1440]
        assert len(day_events) == 1
        assert day_events[0].ts == _at("2026-11-16", 0, 0)
        assert day_events[0].final is False
        # 首根就是夜盘窗口起点 → 不是缺首根的 partial
        assert day_events[0].partial is False

    def test_day_final_is_rejected_when_window_is_incomplete(self) -> None:
        agg = CtpSymbolBarAggregator("rb")
        day = "2026-11-10"
        # 只有收盘前 1m、且夜盘/日盘窗口首根缺失：day 不 final（完整性守卫）
        agg.feed_tick(_tick(_at(day, 14, 59, 0), 3500, 100), "rb2701")
        agg.feed_tick(_tick(_at(day, 14, 59, 30), 3501, 110), "rb2701")
        events = agg.flush_due(_at(day, 15, 0, 1))

        day_events = [event.bar for event in events if event.bar.interval_minutes == 1440]
        assert day_events == []

    def test_contracts_do_not_share_1m_bucket(self) -> None:
        agg = CtpSymbolBarAggregator("rb")
        day = "2026-11-10"
        events = agg.feed_tick(_tick(_at(day, 9, 0, 0), 3500, 100), "rb2601")
        events += agg.feed_tick(_tick(_at(day, 9, 0, 5), 3600, 200), "rb2701")
        events += agg.feed_tick(_tick(_at(day, 9, 0, 20), 3502, 110), "rb2601")
        events += agg.feed_tick(_tick(_at(day, 9, 0, 35), 3603, 220), "rb2701")
        # 换月：2701 的 tick 不混入 2601 的 1m；各自跨分钟时独立闭合
        events += agg.feed_tick(_tick(_at(day, 9, 1, 0), 3503, 120), "rb2601")
        events += agg.feed_tick(_tick(_at(day, 9, 1, 1), 3602, 210), "rb2701")

        closed_1m = [
            event
            for event in events
            if event.bar.interval_minutes == 1 and event.bar.final is True
        ]
        by_contract = {event.contract: event for event in closed_1m}
        assert set(by_contract) == {"rb2601", "rb2701"}
        assert by_contract["rb2601"].bar.close == Price(Decimal("3502"))
        assert by_contract["rb2701"].bar.close == Price(Decimal("3603"))

    def test_flush_due_without_ticks_produces_no_events(self) -> None:
        """零 tick 的品种段末无桶、无 final；不伪造空 bar。"""
        agg = CtpSymbolBarAggregator("rb")

        assert agg.flush_due(_at("2026-11-10", 15, 0, 1)) == []
        assert agg.pending_buckets() == []
        assert agg.open_minute_buckets() == []

    def test_reset_discards_unfinished_bucket(self) -> None:
        agg = CtpSymbolBarAggregator("rb")
        day = "2026-11-10"
        agg.feed_tick(_tick(_at(day, 9, 0, 0), 3500, 100), "rb2701")
        agg.reset()

        assert agg.pending_buckets() == []
        assert agg.open_minute_buckets() == []
        # 重连后新的 tick 不得闭合上一会话的 09:00 桶
        events = agg.feed_tick(_tick(_at(day, 9, 1, 0), 3502, 110), "rb2701")
        assert [
            event.bar
            for event in events
            if event.bar.interval_minutes == 1 and event.bar.ts == _at(day, 9, 0)
        ] == []
