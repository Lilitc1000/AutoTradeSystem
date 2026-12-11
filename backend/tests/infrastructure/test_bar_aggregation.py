"""1m → 5m/15m/60m 本地聚合：边界/午休/夜盘/收盘/换月/缺 1m/幂等。

对应 2026-11-16 TQ 订阅改造：tq_stream 只订阅 1m，大周期必须按交易时段
判定桶结束（10:15 小节休息不是 60m 桶结束，11:30/15:00/夜盘收盘才是），
且 final 只能由 1m final 驱动、同一桶不得重复 final。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.infrastructure.market_data import bar_aggregation
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    AGG_INTERVALS,
    MultiIntervalAggregator,
    TradingCalendarError,
    aggregate_bucket,
    bucket_final_at,
    bucket_start,
    day_window,
    expected_minutes,
    interval_name,
    missing_minutes,
    trading_day_start,
)


def _bar(
    ts: datetime,
    close: float,
    *,
    symbol: str = "rb",
    contract: str = "rb2701",
    volume: int = 10,
    oi: int = 1000,
    final: bool = True,
) -> Bar:
    return Bar(
        symbol=symbol,
        interval_minutes=1,
        ts=ts,
        open=Price(Decimal(str(close - 1))),
        high=Price(Decimal(str(close + 1))),
        low=Price(Decimal(str(close - 2))),
        close=Price(Decimal(str(close))),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal(oi)),
        contract=contract,
        final=final,
    )


def _at(day: str, hour: int, minute: int = 0) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00")


def _feed(
    agg: MultiIntervalAggregator,
    start: datetime,
    count: int,
    *,
    symbol: str = "rb",
    contract: str = "rb2701",
) -> list[Bar]:
    rows: list[Bar] = []
    for index in range(count):
        rows.extend(
            agg.on_final(
                _bar(
                    start + timedelta(minutes=index),
                    3500 + index,
                    symbol=symbol,
                    contract=contract,
                )
            )
        )
    return rows


class TestBucketBoundaries:
    def test_bucket_start_is_left_aligned(self) -> None:
        assert bucket_start(_at("2026-11-10", 9, 7), 5) == _at("2026-11-10", 9, 5)
        assert bucket_start(_at("2026-11-10", 10, 14), 15) == _at("2026-11-10", 10, 0)
        assert bucket_start(_at("2026-11-10", 23, 59), 60) == _at("2026-11-10", 23, 0)

    def test_5m_day_boundaries_skip_breaks(self) -> None:
        day = "2026-11-10"
        assert bucket_final_at("rb", _at(day, 9, 0), 5) == _at(day, 9, 5)
        assert bucket_final_at("rb", _at(day, 10, 10), 5) == _at(day, 10, 15)
        # 10:15–10:30 小节休息：无交易段，不生成空桶
        assert bucket_final_at("rb", _at(day, 10, 15), 5) is None
        assert bucket_final_at("rb", _at(day, 10, 30), 5) == _at(day, 10, 35)
        assert bucket_final_at("rb", _at(day, 11, 25), 5) == _at(day, 11, 30)
        # 午休 11:30–13:30 不生成 11:30/12:00/12:30/13:00 桶
        assert bucket_final_at("rb", _at(day, 11, 30), 5) is None
        assert bucket_final_at("rb", _at(day, 13, 0), 5) is None
        assert bucket_final_at("rb", _at(day, 13, 30), 5) == _at(day, 13, 35)
        assert bucket_final_at("rb", _at(day, 14, 55), 5) == _at(day, 15, 0)

    def test_15m_break_is_bucket_end(self) -> None:
        day = "2026-11-10"
        assert bucket_final_at("rb", _at(day, 9, 0), 15) == _at(day, 9, 15)
        assert bucket_final_at("rb", _at(day, 10, 0), 15) == _at(day, 10, 15)
        assert bucket_final_at("rb", _at(day, 10, 15), 15) is None
        assert bucket_final_at("rb", _at(day, 11, 15), 15) == _at(day, 11, 30)
        assert bucket_final_at("rb", _at(day, 13, 30), 15) == _at(day, 13, 45)

    def test_60m_crosses_small_break_but_not_lunch(self) -> None:
        day = "2026-11-10"
        # 10:00 桶包含 10:00–10:15 + 10:30–11:00，10:15 不是桶结束
        assert bucket_final_at("rb", _at(day, 10, 0), 60) == _at(day, 11, 0)
        # 11:00 桶只含 11:00–11:30（午休后 13:30 已超出桶）
        assert bucket_final_at("rb", _at(day, 11, 0), 60) == _at(day, 11, 30)
        assert bucket_final_at("rb", _at(day, 12, 0), 60) is None
        assert bucket_final_at("rb", _at(day, 14, 0), 60) == _at(day, 15, 0)

    def test_night_session_boundaries(self) -> None:
        night = "2026-11-10"
        # rb 夜盘 21:00–23:00
        assert bucket_final_at("rb", _at(night, 22, 55), 5) == _at(night, 23, 0)
        assert bucket_final_at("rb", _at(night, 23, 0), 60) is None
        # cu 夜盘到 01:00；ag 到 02:30
        assert bucket_final_at("cu", datetime(2026, 11, 11, 0, 0), 60) == datetime(
            2026, 11, 11, 1, 0
        )
        assert bucket_final_at("ag", datetime(2026, 11, 11, 2, 0), 60) == datetime(
            2026, 11, 11, 2, 30
        )
        # 02:30 后无夜盘，03:00 桶不生成
        assert bucket_final_at("ag", datetime(2026, 11, 11, 3, 0), 60) is None

    def test_cffex_sessions(self) -> None:
        day = "2026-11-10"
        assert bucket_final_at("IF", _at(day, 9, 0), 60) == _at(day, 10, 0)
        assert bucket_final_at("IF", _at(day, 9, 15), 15) == _at(day, 9, 30)
        assert bucket_final_at("IF", _at(day, 13, 0), 60) == _at(day, 14, 0)
        # 国债收盘 15:15：15:00 60m 桶到 15:15
        assert bucket_final_at("T", _at(day, 15, 0), 60) == _at(day, 15, 15)


class TestAggregate:
    def test_ohlcv_oi_and_contract_last(self) -> None:
        bars = [
            _bar(_at("2026-11-10", 9, 0), 3500, contract="rb2701", volume=10, oi=100),
            _bar(_at("2026-11-10", 9, 1), 3510, contract="rb2705", volume=20, oi=200),
            _bar(_at("2026-11-10", 9, 2), 3490, contract="rb2705", volume=30, oi=300),
        ]
        result = aggregate_bucket(bars, 5, final=True)
        assert result is not None
        assert result.ts == _at("2026-11-10", 9, 0)
        assert (result.open, result.high, result.low, result.close) == (
            Decimal("3499"),
            Decimal("3511"),
            Decimal("3488"),
            Decimal("3490"),
        )
        assert Decimal(result.volume) == Decimal("60")
        assert Decimal(result.open_interest) == Decimal("300")
        assert result.contract == "rb2705"
        assert result.final is True

    def test_missing_minutes_only_counts_session_minutes(self) -> None:
        day = "2026-11-10"
        expected = expected_minutes("rb", _at(day, 9, 0), _at(day, 9, 5))
        assert len(expected) == 5
        bars = [
            _bar(_at(day, 9, 0), 3500),
            _bar(_at(day, 9, 1), 3501),
            _bar(_at(day, 9, 3), 3503),
            _bar(_at(day, 9, 4), 3504),
        ]
        assert missing_minutes(bars, "rb", _at(day, 9, 0), 5) == 1
        # 午休段没有 1m 不算缺口
        assert missing_minutes([], "rb", _at(day, 12, 0), 5) == 0


class TestMultiIntervalAggregator:
    def test_final_only_after_last_1m_and_idempotent(self) -> None:
        agg = MultiIntervalAggregator("rb")
        rows = _feed(agg, _at("2026-11-10", 9, 0), 4)
        # 5m 09:00 桶要到 09:04 的 1m final 才结束（3m 桶 09:00 此时已闭合）
        assert not any(bar.interval_minutes == 5 for bar in rows)
        rows = _feed(agg, _at("2026-11-10", 9, 4), 1)
        assert [(bar.ts, bar.interval_minutes) for bar in rows if bar.interval_minutes == 5] == [
            (_at("2026-11-10", 9, 0), 5)
        ]
        # 同一桶再次收到 1m（重复/补写）不得二次 final
        assert agg.on_final(_bar(_at("2026-11-10", 9, 4), 3504)) == []
        assert agg.pop_late_bars() == [("5m", _at("2026-11-10", 9, 4))]

    def test_forming_never_finalizes_bucket(self) -> None:
        agg = MultiIntervalAggregator("rb")
        forming = _bar(_at("2026-11-10", 9, 0), 3500, final=False)
        rows = agg.on_forming(forming)
        # day 首根是前一交易日 21:00（rb 有夜盘），09:00 缺首根 → 仍发 partial forming
        assert {bar.interval_minutes for bar in rows} == {3, 5, 15, 30, 60, 240, 1440}
        assert all(bar.final is False for bar in rows)
        day = next(bar for bar in rows if bar.interval_minutes == 1440)
        assert day.ts == _at("2026-11-10", 0, 0)
        assert day.partial is True  # 缺首根：只供展示，不落盘/不驱动策略
        assert agg.on_final(_bar(_at("2026-11-10", 9, 0), 3500)) == []
        # forming 同分钟已有 final 后不再覆盖
        agg.on_final(_bar(_at("2026-11-10", 9, 1), 3501))
        assert agg.on_forming(_bar(_at("2026-11-10", 9, 1), 9999, final=False)) == []

    def test_60m_final_waits_until_1100_after_small_break(self) -> None:
        agg = MultiIntervalAggregator("rb")
        rows = _feed(agg, _at("2026-11-10", 10, 0), 15)  # 10:00–10:14
        assert all(bar.interval_minutes != 60 for bar in rows)
        rows = _feed(agg, _at("2026-11-10", 10, 30), 30)  # 10:30–10:59
        sixties = [bar for bar in rows if bar.interval_minutes == 60]
        assert len(sixties) == 1
        assert sixties[0].ts == _at("2026-11-10", 10, 0)
        assert Decimal(sixties[0].volume) == Decimal("450")

    def test_close_and_lunch_boundaries(self) -> None:
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb")
        rows = _feed(agg, _at(day, 11, 0), 30)  # 11:00–11:29
        assert any(
            bar.interval_minutes == 60 and bar.ts == _at(day, 11, 0) for bar in rows
        )
        rows = _feed(agg, _at(day, 14, 0), 60)  # 14:00–14:59
        assert any(
            bar.interval_minutes == 5 and bar.ts == _at(day, 14, 55) for bar in rows
        )
        assert any(
            bar.interval_minutes == 60 and bar.ts == _at(day, 14, 0) for bar in rows
        )

    def test_seed_skips_buckets_at_or_before_watermark(self) -> None:
        agg = MultiIntervalAggregator("rb")
        agg.restore_watermarks({"5m": _at("2026-11-10", 9, 0)})
        bars = [_bar(_at("2026-11-10", 9, minute), 3500 + minute) for minute in range(10)]
        rows = agg.seed(bars)
        assert [bar.ts for bar in rows if bar.interval_minutes == 5] == [
            _at("2026-11-10", 9, 5)
        ]

    def test_seeded_1m_replay_is_not_late(self) -> None:
        """seed 已补写 14:59 派生桶后，实时回放同一 1m 不得再判 late。

        夜盘 21:00 启动：seed 用 TQ 200 根补写 14:59 派生桶并推进水位，
        1m 水位回退一根使实时路径再次发布 14:59；这不是真正的新迟到，
        不得为每个派生周期重复写 ``late_1m`` dirty（54 个伪脏）。
        """
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb", {"5m": 5})
        bars = [_bar(_at(day, 14, minute), 3500 + minute) for minute in range(55, 60)]
        agg.seed(bars)
        assert agg.pop_late_bars() == []

        assert agg.on_final(_bar(_at(day, 14, 59), 3599), now=_at(day, 15, 0)) == []
        assert agg.pop_late_bars() == []

    def test_new_late_1m_after_seed_is_still_recorded(self) -> None:
        """seed 未消费过的真正新迟到 1m 仍必须登记（供调用方写 dirty）。"""
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb", {"5m": 5})
        # seed 09:00 桶缺首根 → 跳过并推进水位；09:00 从未被 seed 消费
        agg.seed([_bar(_at(day, 9, minute), 3500 + minute) for minute in range(2, 10)])
        assert agg.pop_late_bars() == []

        agg.on_final(_bar(_at(day, 9, 0), 3500), now=_at(day, 9, 6))
        assert ("5m", _at(day, 9, 0)) in agg.pop_late_bars()

    def test_repeated_seed_of_same_1m_does_not_record_late(self) -> None:
        """重连/重复订阅再次 seed 同一 1m 时不得重复登记 seed 迟到。"""
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb", {"5m": 5})
        bars = [_bar(_at(day, 14, minute), 3500 + minute) for minute in range(55, 60)]
        agg.seed(bars)
        assert agg.pop_late_bars() == []

        agg.seed(bars)
        assert agg.pop_late_bars() == []

    def test_missing_1m_is_recorded_as_gap(self) -> None:
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb")
        for minute in (0, 1, 3, 4):
            agg.on_final(_bar(_at(day, 9, minute), 3500 + minute))
        assert agg.on_final(_bar(_at(day, 9, 4), 3504)) == []
        gaps = agg.pop_gaps()
        five = [gap for gap in gaps if gap.interval == "5m"]
        assert len(five) == 1
        assert five[0].bucket_ts == _at(day, 9, 0)
        assert five[0].missing_minutes == 1
        assert five[0].late is False

    def test_realtime_missing_middle_1m_is_not_finalized(self) -> None:
        """实时缺中间 1m 不得 final/发布/落盘（与 seed 同口径），只登记 gap。"""
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb", {"5m": 5})
        for minute in (0, 1, 3):  # 缺 09:02
            agg.on_final(_bar(_at(day, 9, minute), 3500 + minute), now=_at(day, 9, minute))
        # 09:04 到齐但桶仍缺 09:02 → 不返回 final（上层因此不发布/不落盘/不驱动策略）
        assert agg.on_final(_bar(_at(day, 9, 4), 3504), now=_at(day, 9, 6)) == []
        gaps = agg.pop_gaps()
        assert [(gap.interval, gap.bucket_ts, gap.missing_minutes, gap.late) for gap in gaps] == [
            ("5m", _at(day, 9, 0), 1, False)
        ]
        # 水位已推进：迟到 1m 不得重开同桶再 final
        assert agg.pending_buckets() == []
        agg.on_final(_bar(_at(day, 9, 2), 3502), now=_at(day, 9, 7))
        assert ("5m", _at(day, 9, 2)) in agg.pop_late_bars()

    def test_realtime_missing_first_1m_is_not_finalized(self) -> None:
        """实时缺首根 1m 时 open 已失真，不得 final（只登记 gap）。"""
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb", {"5m": 5})
        for minute in (1, 2, 3, 4):  # 缺首根 09:00
            agg.on_final(_bar(_at(day, 9, minute), 3500 + minute), now=_at(day, 9, minute))
        gaps = agg.pop_gaps()
        assert [(gap.bucket_ts, gap.missing_minutes, gap.late) for gap in gaps] == [
            (_at(day, 9, 0), 1, False)
        ]
        assert agg.pending_buckets() == []

    def test_seed_skips_incomplete_bucket_and_advances_watermark(self) -> None:
        """200 根 seed 的头部截断桶不得产出 final（不落盘）。"""
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb", {"5m": 5})
        bars = [_bar(_at(day, 9, minute), 3500 + minute) for minute in range(2, 10)]
        rows = agg.seed(bars)
        # 09:00 桶缺 09:00/09:01 → 跳过；09:05 桶（09:05–09:09）完整 → 补写
        assert [(bar.ts, bar.interval_minutes) for bar in rows] == [
            (_at(day, 9, 5), 5)
        ]
        # 水位已推进到 09:05：后续迟到 1m 不得重开不完整桶再 final
        agg.seed([_bar(_at(day, 9, 0), 3500)])
        assert agg.pending_buckets() == []
        assert ("5m", _at(day, 9, 0)) in agg.pop_late_bars()

    def test_late_final_is_gap_only_and_not_republished(self) -> None:
        """桶结束超过宽限才处理到 → 只 data_gap，不发布/不重开。"""
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb", {"5m": 5})
        agg.on_final(_bar(_at(day, 9, 5), 3505), now=_at(day, 9, 5))
        # 09:05 桶 09:10 结束；09:30 才处理到 → 迟到（>5 分钟宽限）
        assert agg.on_final(_bar(_at(day, 9, 9), 3509), now=_at(day, 9, 30)) == []
        gaps = agg.pop_gaps()
        assert len(gaps) == 1
        assert gaps[0].interval == "5m"
        assert gaps[0].bucket_ts == _at(day, 9, 5)
        assert gaps[0].late is True
        # 水位已推进：后续迟到 1m 只登记 late，不重开桶
        agg.on_final(_bar(_at(day, 9, 7), 3507), now=_at(day, 9, 31))
        assert agg.pending_buckets() == []
        assert ("5m", _at(day, 9, 7)) in agg.pop_late_bars()

    def test_final_within_grace_is_published(self) -> None:
        """宽限内的正常 final 不受影响（桶必须完整）。"""
        day = "2026-11-10"
        agg = MultiIntervalAggregator("rb", {"5m": 5})
        for minute in range(4):
            agg.on_final(_bar(_at(day, 9, minute), 3500 + minute), now=_at(day, 9, minute))
        rows = agg.on_final(_bar(_at(day, 9, 4), 3504), now=_at(day, 9, 6))
        assert [(bar.ts, bar.interval_minutes) for bar in rows] == [
            (_at(day, 9, 0), 5)
        ]

    def test_night_roll_keeps_last_contract(self) -> None:
        night = _at("2026-11-10", 21, 0)
        agg = MultiIntervalAggregator("ag")
        agg.on_final(_bar(night, 5000, symbol="ag", contract="ag2701"))
        rows = _feed(
            agg,
            night + timedelta(minutes=1),
            59,
            symbol="ag",
            contract="ag2701",
        )
        sixties = [bar for bar in rows if bar.interval_minutes == 60]
        assert len(sixties) == 1
        assert sixties[0].ts == night
        assert sixties[0].contract == "ag2701"


class TestExtendedIntervalBoundaries:
    """3m/30m/4h：自然时钟左对齐 + session 边界（与实时/ build_intervals 同口径）。"""

    def test_3m_boundaries(self) -> None:
        day = "2026-11-10"
        assert bucket_final_at("rb", _at(day, 9, 0), 3) == _at(day, 9, 3)
        assert bucket_final_at("rb", _at(day, 10, 12), 3) == _at(day, 10, 15)
        assert bucket_final_at("rb", _at(day, 10, 15), 3) is None
        assert bucket_final_at("rb", _at(day, 10, 30), 3) == _at(day, 10, 33)
        assert bucket_final_at("rb", _at(day, 14, 57), 3) == _at(day, 15, 0)
        assert bucket_final_at("rb", _at(day, 22, 57), 3) == _at(day, 23, 0)

    def test_30m_boundaries(self) -> None:
        day = "2026-11-10"
        assert bucket_final_at("rb", _at(day, 10, 0), 30) == _at(day, 10, 15)
        assert bucket_final_at("rb", _at(day, 10, 30), 30) == _at(day, 11, 0)
        assert bucket_final_at("rb", _at(day, 11, 0), 30) == _at(day, 11, 30)
        assert bucket_final_at("rb", _at(day, 11, 30), 30) is None
        assert bucket_final_at("rb", _at(day, 13, 0), 30) is None
        assert bucket_final_at("rb", _at(day, 13, 30), 30) == _at(day, 14, 0)
        # 国债 15:00 桶到 15:15 收盘
        assert bucket_final_at("T", _at(day, 15, 0), 30) == _at(day, 15, 15)

    def test_4h_boundaries(self) -> None:
        day = "2026-11-10"
        assert bucket_final_at("rb", _at(day, 8, 0), 240) == _at(day, 11, 30)
        assert bucket_final_at("rb", _at(day, 12, 0), 240) == _at(day, 15, 0)
        assert bucket_final_at("rb", _at(day, 20, 0), 240) == _at(day, 23, 0)
        # rb 23:00 收盘：00:00 桶（00:00–04:00）无交易段
        assert bucket_final_at("rb", _at(day, 0, 0), 240) is None
        assert bucket_final_at("ag", _at(day, 0, 0), 240) == _at(day, 2, 30)
        assert bucket_final_at("T", _at(day, 12, 0), 240) == _at(day, 15, 15)

    def test_interval_name_maps_page_cycles(self) -> None:
        assert interval_name(3) == "3m"
        assert interval_name(60) == "60m"
        assert interval_name(240) == "4h"
        assert interval_name(1440) == "day"
        assert set(AGG_INTERVALS) == {"3m", "5m", "15m", "30m", "60m", "4h", "day"}

    def test_3m_aggregates_only_after_bucket_close(self) -> None:
        agg = MultiIntervalAggregator("rb", {"3m": 3})
        rows = _feed(agg, _at("2026-11-10", 9, 0), 2)
        assert rows == []
        rows = _feed(agg, _at("2026-11-10", 9, 2), 1)
        assert [(bar.ts, bar.interval_minutes) for bar in rows] == [
            (_at("2026-11-10", 9, 0), 3)
        ]

    def test_seed_supports_extended_intervals(self) -> None:
        agg = MultiIntervalAggregator("rb", {"3m": 3, "30m": 30, "4h": 240})
        bars = [
            _bar(_at("2026-11-10", 9, minute), 3500 + minute)
            for minute in range(30)
        ]
        rows = agg.seed(bars)
        threes = [bar for bar in rows if bar.interval_minutes == 3]
        assert [bar.ts for bar in threes] == [
            _at("2026-11-10", 9, 0),
            _at("2026-11-10", 9, 3),
            _at("2026-11-10", 9, 6),
            _at("2026-11-10", 9, 9),
            _at("2026-11-10", 9, 12),
            _at("2026-11-10", 9, 15),
            _at("2026-11-10", 9, 18),
            _at("2026-11-10", 9, 21),
            _at("2026-11-10", 9, 24),
            _at("2026-11-10", 9, 27),
        ]
        assert [(bar.ts, bar.interval_minutes) for bar in rows if bar.interval_minutes == 30] == [
            (_at("2026-11-10", 9, 0), 30)
        ]
        # 4h 08:00 桶要到 11:30 才闭合，seed 窗口内不得提前 final
        assert not any(bar.interval_minutes == 240 for bar in rows)

    def test_4h_gap_bucket_not_finalized_but_gap_end_is_session_close(self) -> None:
        agg = MultiIntervalAggregator("rb", {"4h": 240})
        # 08:00 桶 [08:00,12:00) 的交易段到 11:30 结束，但 1m 严重缺根 → 不 final
        agg.on_final(_bar(_at("2026-11-10", 9, 0), 3500))
        rows = agg.on_final(_bar(_at("2026-11-10", 11, 29), 3530))
        assert [bar for bar in rows if bar.interval_minutes == 240] == []
        gaps = [gap for gap in agg.pop_gaps() if gap.interval == "4h"]
        assert gaps and gaps[0].bucket_end == _at("2026-11-10", 11, 30)
        assert gaps[0].missing_minutes > 0 and gaps[0].late is False


class TestDayTradingDayAttribution:
    """day：全部从 1m 聚合，按交易日归属（夜盘归下一交易日，禁止自然午夜切）。"""

    def test_trading_day_start_rolls_night_and_weekend(self) -> None:
        # 周一 21:00 → 周二；周二凌晨 → 周二；周五 21:00（理论）→ 下周一
        assert trading_day_start(_at("2026-11-09", 21, 0)) == _at("2026-11-10", 0, 0)
        assert trading_day_start(_at("2026-11-10", 0, 30)) == _at("2026-11-10", 0, 0)
        assert trading_day_start(_at("2026-11-13", 21, 0)) == _at("2026-11-16", 0, 0)
        # 周六凌晨（周五夜盘跨零点，静态表防御）→ 下周一
        assert trading_day_start(_at("2026-11-14", 1, 0)) == _at("2026-11-16", 0, 0)
        assert bucket_start(_at("2026-11-09", 21, 0), 1440) == _at("2026-11-10", 0, 0)

    def test_day_window_night_belongs_to_next_trading_day(self) -> None:
        # 周二交易日：周一 21:00 → 周二 15:00
        assert day_window("rb", _at("2026-11-10", 0, 0)) == (
            _at("2026-11-09", 21, 0),
            _at("2026-11-10", 15, 0),
        )
        # 周五交易日：周四 21:00 → 周五 15:00
        assert day_window("rb", _at("2026-11-13", 0, 0)) == (
            _at("2026-11-12", 21, 0),
            _at("2026-11-13", 15, 0),
        )

    def test_monday_window_starts_from_friday_night(self) -> None:
        """周一交易日窗口必须 [周五 21:00, 周一 15:00)——夜盘在前一交易日。"""
        assert day_window("rb", _at("2026-11-16", 0, 0)) == (
            _at("2026-11-13", 21, 0),
            _at("2026-11-16", 15, 0),
        )

    def test_day_after_holiday_has_no_previous_night(self) -> None:
        """长假前最后交易日当晚无夜盘：节后首日窗口从当日日盘首根开始。"""
        # 2026-10-01~10-07 休市，09-30（周三）是节前最后交易日
        assert day_window("rb", _at("2026-10-08", 0, 0)) == (
            _at("2026-10-08", 9, 0),
            _at("2026-10-08", 15, 0),
        )
        # 节前最后交易日自身：前一交易日 09-29 的夜盘正常归属
        assert day_window("rb", _at("2026-09-30", 0, 0)) == (
            _at("2026-09-29", 21, 0),
            _at("2026-09-30", 15, 0),
        )

    def test_no_night_and_cffex_day_window(self) -> None:
        # 无夜盘品种：即便周二也不含前一夜盘，09:00 开盘
        assert day_window("wr", _at("2026-11-10", 0, 0)) == (
            _at("2026-11-10", 9, 0),
            _at("2026-11-10", 15, 0),
        )
        # CFFEX 09:30 开盘、股指 15:00 / 国债 15:15 收盘
        assert day_window("IF", _at("2026-11-10", 0, 0)) == (
            _at("2026-11-10", 9, 30),
            _at("2026-11-10", 15, 0),
        )
        assert day_window("T", _at("2026-11-10", 0, 0)) == (
            _at("2026-11-10", 9, 30),
            _at("2026-11-10", 15, 15),
        )

    def test_day_final_includes_night_and_closes_at_day_session_end(self) -> None:
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        agg.on_final(_bar(_at("2026-11-09", 21, 0), 3500, volume=10))
        agg.on_final(_bar(_at("2026-11-09", 21, 1), 3510, volume=20))
        assert agg.on_final(_bar(_at("2026-11-10", 9, 0), 3520, volume=30)) == []
        assert agg.on_final(_bar(_at("2026-11-10", 9, 1), 3530, volume=40)) == []
        rows = agg.on_final(_bar(_at("2026-11-10", 14, 59), 3540, volume=50))
        assert len(rows) == 1
        day = rows[0]
        assert day.interval_minutes == 1440
        assert day.ts == _at("2026-11-10", 0, 0)
        assert day.open == Price(Decimal("3499"))  # 夜盘 21:00 首根
        assert day.close == Price(Decimal("3540"))
        assert Decimal(day.volume) == Decimal("150")
        assert day.final is True and day.provisional is False
        assert day.partial is False  # 首根完整 → 正式 day final

    def test_day_skips_when_first_bar_is_missing(self) -> None:
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        agg.on_final(_bar(_at("2026-11-10", 9, 0), 3500))
        rows = agg.on_final(_bar(_at("2026-11-10", 14, 59), 3540))
        assert rows == []
        assert agg.pending_buckets() == []

    def test_day_skips_unknown_symbol_without_sessions(self) -> None:
        agg = MultiIntervalAggregator("zz", {"day": 1440})
        assert agg.on_final(_bar(_at("2026-11-10", 9, 0), 3500, symbol="zz")) == []
        assert agg.on_final(_bar(_at("2026-11-10", 14, 59), 3540, symbol="zz")) == []
        assert agg.pending_buckets() == []

    def test_day_skips_when_calendar_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _raise(_day: object) -> bool:
            raise TradingCalendarError("test: 日历不可用")

        monkeypatch.setattr(bar_aggregation, "is_trading_day", _raise)
        agg = MultiIntervalAggregator("rb")
        rows: list[Bar] = []
        for minute in range(5):
            rows = agg.on_final(_bar(_at("2026-11-10", 9, minute), 3500 + minute))
        # day fail-closed skip，分钟周期（含 5m）照常产出
        assert 5 in {bar.interval_minutes for bar in rows}
        assert all(bar.interval_minutes != 1440 for bar in rows)

    def test_day_ignores_out_of_window_holiday_night_bar(self) -> None:
        """节后首日窗口不含长假前最后交易日晚的 1m（当晚按规则无夜盘）。"""
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        # 脏数据：09-30 21:00 若被误当成夜盘会污染 10-08 的日 K
        agg.on_final(_bar(_at("2026-09-30", 21, 0), 9999, volume=999))
        agg.on_final(_bar(_at("2026-10-08", 9, 0), 3500, volume=10))
        rows = agg.on_final(_bar(_at("2026-10-08", 14, 59), 3540, volume=20))
        assert len(rows) == 1
        assert rows[0].ts == _at("2026-10-08", 0, 0)
        assert rows[0].open == Price(Decimal("3499"))
        assert Decimal(rows[0].volume) == Decimal("30")

    def test_monday_day_bar_includes_friday_night_session(self) -> None:
        """周五夜盘进行中/周一 forming：day 桶必须从周五 21:00 首根开始。"""
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        agg.on_final(_bar(_at("2026-11-13", 21, 0), 3500, volume=10))
        agg.on_final(_bar(_at("2026-11-13", 21, 1), 3510, volume=20))
        assert agg.on_final(_bar(_at("2026-11-16", 9, 1), 3520, volume=30)) == []
        rows = agg.on_final(_bar(_at("2026-11-16", 14, 59), 3540, volume=40))
        assert len(rows) == 1
        day = rows[0]
        assert day.ts == _at("2026-11-16", 0, 0)
        assert day.open == Price(Decimal("3499"))  # 周五 21:00 首根
        assert day.close == Price(Decimal("3540"))
        assert Decimal(day.volume) == Decimal("100")

    def test_no_night_symbol_day_bar_has_no_night_prefix(self) -> None:
        """无夜盘品种（IF）：day 聚合窗口就是当日 09:30–15:00。"""
        agg = MultiIntervalAggregator("IF", {"day": 1440})
        agg.on_final(_bar(_at("2026-11-10", 9, 30), 3500, symbol="IF", contract="IF2612"))
        rows = agg.on_final(
            _bar(_at("2026-11-10", 14, 59), 3540, symbol="IF", contract="IF2612")
        )
        assert [bar.ts for bar in rows] == [_at("2026-11-10", 0, 0)]
        assert rows[0].open == Price(Decimal("3499"))

    def test_seed_day_supports_watermark_and_full_window(self) -> None:
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        agg.restore_watermarks({"day": _at("2026-11-10", 0, 0)})
        rows = agg.seed(
            [
                _bar(_at("2026-11-10", 21, 0), 3600),
                _bar(_at("2026-11-11", 9, 0), 3610),
                _bar(_at("2026-11-11", 14, 59), 3620),
            ]
        )
        assert [(bar.ts, bar.interval_minutes) for bar in rows] == [
            (_at("2026-11-11", 0, 0), 1440)
        ]

    def test_day_watermark_skips_finalized_trading_day(self) -> None:
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        agg.restore_watermarks({"day": _at("2026-11-10", 0, 0)})
        agg.on_final(_bar(_at("2026-11-10", 9, 0), 3500))
        assert agg.pop_late_bars() == [("day", _at("2026-11-10", 9, 0))]
        # 11-10 21:00 夜盘归 11-11：可正常产出
        agg.on_final(_bar(_at("2026-11-10", 21, 0), 3600))
        rows = agg.on_final(_bar(_at("2026-11-11", 14, 59), 3640))
        assert [bar.ts for bar in rows] == [_at("2026-11-11", 0, 0)]

    def test_day_provisional_propagates_and_tq_override_clears(self) -> None:
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        # 夜盘/日盘已由 TQ 定稿，仅段末 tick 兜底是 provisional
        for ts in (_at("2026-11-09", 21, 0), _at("2026-11-10", 9, 0)):
            agg.on_final(_bar(ts, 3500))
        rows = agg.on_final(
            replace(_bar(_at("2026-11-10", 14, 59), 3540), provisional=True)
        )
        assert len(rows) == 1 and rows[0].provisional is True
        corrected = agg.override_final(_bar(_at("2026-11-10", 14, 59), 3540))
        assert len(corrected) == 1
        assert corrected[0].ts == _at("2026-11-10", 0, 0)
        assert corrected[0].provisional is False

    def test_day_forming_marks_partial_without_first_bar(self) -> None:
        """启动晚于夜盘首根：day forming 仍发布（partial=True），只展示不落盘。"""
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        # 只有日盘 1m：窗口首根 11-09 21:00 缺失 → partial forming
        rows = agg.on_forming(_bar(_at("2026-11-10", 9, 0), 3500, final=False))
        assert len(rows) == 1
        assert rows[0].ts == _at("2026-11-10", 0, 0)
        assert rows[0].final is False
        assert rows[0].partial is True
        # 首根就是当日窗口起点（无夜盘/首根已到）→ 正常 forming，不算 partial
        agg_if = MultiIntervalAggregator("IF", {"day": 1440})
        day_forming = agg_if.on_forming(
            _bar(_at("2026-11-10", 9, 30), 4000, symbol="IF", contract="IF2612", final=False)
        )
        assert len(day_forming) == 1
        assert day_forming[0].final is False
        assert day_forming[0].partial is False

    def test_late_start_day_partial_forming_then_final_requires_complete_window(self) -> None:
        """盘中可发 partial day forming；首根仍缺失时 final 不发布（不落盘）。"""
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        # 启动晚于夜盘首根：第一根 1m final 是 11-10 09:00
        assert [b for b in agg.on_final(_bar(_at("2026-11-10", 9, 0), 3500)) if b.interval_minutes == 1440] == []
        # 盘中 day forming 可见并实时跳动
        partial_rows = [
            b
            for b in agg.on_forming(_bar(_at("2026-11-10", 9, 1), 3501, final=False))
            if b.interval_minutes == 1440
        ]
        assert len(partial_rows) == 1
        assert partial_rows[0].final is False and partial_rows[0].partial is True
        # 收盘时刻首根仍缺失 → final 不发布、桶被放弃（不落盘）
        assert [
            b
            for b in agg.on_final(_bar(_at("2026-11-10", 14, 59), 3540))
            if b.interval_minutes == 1440
        ] == []
        assert agg.pending_buckets() == []
        # 放弃后不再发布 partial forming
        assert [
            b
            for b in agg.on_forming(_bar(_at("2026-11-10", 14, 58), 3540, final=False))
            if b.interval_minutes == 1440
        ] == []

    def test_day_partial_forming_clears_when_first_bar_arrives(self) -> None:
        """夜盘中首根迟到：partial forming 后首根到达，聚合值随桶更新且 complete。"""
        agg = MultiIntervalAggregator("rb", {"day": 1440})
        # 首根 21:00 的 forming 已到 → 非 partial
        first = [
            b
            for b in agg.on_forming(_bar(_at("2026-11-13", 21, 0), 3500, final=False))
            if b.interval_minutes == 1440
        ]
        assert len(first) == 1 and first[0].partial is False
        # 首根之后继续跳动
        nxt = [
            b
            for b in agg.on_forming(_bar(_at("2026-11-13", 21, 1), 3520, final=False))
            if b.interval_minutes == 1440
        ]
        assert len(nxt) == 1
        assert nxt[0].ts == _at("2026-11-16", 0, 0)  # 周五夜盘归下周一
        assert nxt[0].partial is False
        assert nxt[0].close == Price(Decimal("3520"))


class TestProvisionalPropagation:
    """2026-11-16 review：tick 兜底的 provisional 必须传播到本地聚合大周期。"""

    def test_tick_provisional_1m_marks_big_interval_provisional(self) -> None:
        agg = MultiIntervalAggregator("rb")
        rows: list[Bar] = []
        for minute in range(25, 30):
            bar = replace(
                _bar(_at("2026-11-10", 11, minute), 3500 + minute),
                provisional=True,
            )
            rows = agg.on_final(bar)
        # 11:25–11:29 完整闭合 5m + 3m 11:27 桶；15m/60m 桶缺更早的 1m → 不 final
        assert {bar.interval_minutes for bar in rows} == {3, 5}
        assert all(bar.final is True for bar in rows)
        assert all(bar.provisional is True for bar in rows)

    def test_tq_override_clears_provisional_even_when_values_equal(self) -> None:
        """TQ final 后到、值相同也必须重算，把 provisional 清成正式终态。"""
        agg = MultiIntervalAggregator("rb")
        last = _at("2026-11-10", 11, 29)
        # 11:00–11:28 已由 TQ 定稿；仅末根是 tick 兜底的 provisional
        for minute in range(0, 29):
            agg.on_final(_bar(_at("2026-11-10", 11, minute), 3500 + minute))
        provisional_last = replace(_bar(last, 3529), provisional=True)
        provisional_rows = agg.on_final(provisional_last)
        assert {bar.interval_minutes for bar in provisional_rows} == {3, 5, 15, 30, 60}
        assert all(bar.provisional is True for bar in provisional_rows)

        tq_same = _bar(last, 3529)  # 数值完全相同，来源为 TQ
        rows = agg.override_final(tq_same)
        # day 桶首根缺失（11-09 21:00 不在测试序列）→ 不参与重算；
        # 4h 08:00 桶缺根未 final → 不在最近定稿窗口
        assert {bar.interval_minutes for bar in rows} == {3, 5, 15, 30, 60}
        assert all(bar.provisional is False for bar in rows)
        # 同值同来源幂等：不再产生覆盖
        assert agg.override_final(tq_same) == []

    def test_seed_rejects_provisional_bars(self) -> None:
        agg = MultiIntervalAggregator("rb")
        seeded = agg.seed(
            [replace(_bar(_at("2026-11-10", 11, 29), 3529), provisional=True)]
        )
        assert seeded == []
        assert agg.pending_buckets() == []
