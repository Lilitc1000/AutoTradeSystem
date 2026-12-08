"""BarAggregator 测试：tick 流 → bar 聚合。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.market_data_dto import Bar, Tick
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.infrastructure.market_data.bar_aggregator import BarAggregator

T0 = datetime(2026, 10, 16, 9, 30, tzinfo=UTC)


def tick(ts: datetime, price: str, volume: str = "1", oi: str = "10") -> Tick:
    return Tick(
        symbol="rb",
        ts=ts,
        last_price=Price(Decimal(price)),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal(oi)),
    )


class TestAggregation:
    def test_single_period(self) -> None:
        agg = BarAggregator("rb", 15)
        assert agg.on_tick(tick(T0, "3500", volume="1")) is None
        assert agg.on_tick(tick(T0 + timedelta(minutes=1), "3510", volume="2")) is None
        assert agg.on_tick(tick(T0 + timedelta(minutes=2), "3505", volume="3")) is None
        bar = agg.flush()
        assert bar is not None
        assert bar.open == Price(Decimal("3500"))
        assert bar.high == Price(Decimal("3510"))
        assert bar.low == Price(Decimal("3500"))
        assert bar.close == Price(Decimal("3505"))
        assert bar.volume == Quantity(Decimal("2"))  # 累计量差值：3 - 1
        assert bar.ts == T0

    def test_period_boundary_closes_bar(self) -> None:
        agg = BarAggregator("rb", 15)
        agg.on_tick(tick(T0, "3500"))
        agg.on_tick(tick(T0 + timedelta(minutes=14), "3510"))
        # 第 15 分钟 tick 触发上一根闭合
        closed = agg.on_tick(tick(T0 + timedelta(minutes=15), "3520"))
        assert closed is not None
        assert closed.open == Price(Decimal("3500"))
        assert closed.close == Price(Decimal("3510"))
        assert closed.ts == T0
        # 新周期开始
        bar = agg.flush()
        assert bar is not None
        assert bar.open == Price(Decimal("3520"))
        assert bar.ts == T0 + timedelta(minutes=15)

    def test_volume_is_period_delta_and_oi_is_last(self) -> None:
        """CTP 语义：volume 是当日累计量（bar 取周期差值），oi 是存量（取期末值）。"""
        agg = BarAggregator("rb", 15)
        agg.on_tick(tick(T0, "3500", volume="100", oi="100"))  # 周期首 tick（基准）
        agg.on_tick(tick(T0 + timedelta(minutes=1), "3501", volume="103", oi="50"))
        bar = agg.flush()
        assert bar is not None
        assert bar.volume == Quantity(Decimal("3"))  # 103 - 100（差值，非累加）
        assert bar.open_interest == Quantity(Decimal("50"))  # 期末值（非累加）

    def test_flush_empty_returns_none(self) -> None:
        agg = BarAggregator("rb", 15)
        assert agg.flush() is None

    def test_bucket_floors_to_interval(self) -> None:
        agg = BarAggregator("rb", 30)
        # 09:47 → 周期起点 09:30
        assert agg._bucket_of(datetime(2026, 10, 16, 9, 47)) == datetime(2026, 10, 16, 9, 30)

    def test_invalid_interval(self) -> None:
        with pytest.raises(ValueError, match="必须为正"):
            BarAggregator("rb", 0)


class TestSnapshot:
    def test_snapshot_without_ticks_returns_none(self) -> None:
        assert BarAggregator("rb", 1).snapshot() is None

    def test_snapshot_is_read_only_and_marks_forming(self) -> None:
        """snapshot 只读：不闭合、不重置，后续 tick 仍聚合到同一根。"""
        agg = BarAggregator("rb", 1)
        agg.on_tick(tick(T0, "3500", volume="100", oi="10"))
        first = agg.snapshot()
        assert first is not None
        assert first.final is False
        assert first.ts == T0

        agg.on_tick(tick(T0 + timedelta(seconds=20), "3510", volume="110", oi="12"))
        second = agg.snapshot()
        assert second is not None
        assert second.final is False
        assert second.ts == first.ts
        assert second.open == first.open
        assert second.high == Price(Decimal("3510"))
        assert second.close == Price(Decimal("3510"))
        assert second.volume == Quantity(Decimal("10"))
        assert second.open_interest == Quantity(Decimal("12"))

        closed = agg.flush()
        assert closed is not None
        assert closed.final is True
        assert closed.close == second.close
        assert closed.volume == second.volume

    def test_second_level_snapshot_follows_each_tick(self) -> None:
        """秒级多次 snapshot 的 OHLCV/OI 随 tick 实时变化。"""
        agg = BarAggregator("rb", 1)
        samples: list[tuple[Price, Price, Price, Quantity, Quantity]] = []
        for sec, price, volume, oi in (
            (0, "3500", "100", "10"),
            (1, "3503", "101", "11"),
            (2, "3498", "103", "9"),
        ):
            assert agg.on_tick(tick(T0 + timedelta(seconds=sec), price, volume=volume, oi=oi)) is None
            snap = agg.snapshot()
            assert snap is not None
            assert snap.final is False
            samples.append((snap.close, snap.high, snap.low, snap.volume, snap.open_interest))

        assert samples == [
            # 周期首 tick：成交量差值基准即自身 → 0
            (
                Price(Decimal("3500")),
                Price(Decimal("3500")),
                Price(Decimal("3500")),
                Quantity(Decimal("0")),
                Quantity(Decimal("10")),
            ),
            (
                Price(Decimal("3503")),
                Price(Decimal("3503")),
                Price(Decimal("3500")),
                Quantity(Decimal("1")),
                Quantity(Decimal("11")),
            ),
            (
                Price(Decimal("3498")),
                Price(Decimal("3503")),
                Price(Decimal("3498")),
                Quantity(Decimal("3")),
                Quantity(Decimal("9")),
            ),
        ]

    def test_minute_boundary_closed_bar_is_final_and_snapshot_is_next_forming(self) -> None:
        agg = BarAggregator("rb", 1)
        agg.on_tick(tick(T0, "3500", volume="100", oi="10"))
        forming = agg.snapshot()
        assert forming is not None
        assert forming.ts == T0
        assert forming.final is False

        closed = agg.on_tick(tick(T0 + timedelta(minutes=1), "3510", volume="101", oi="11"))
        assert closed is not None
        assert closed.ts == T0
        assert closed.final is True

        next_forming = agg.snapshot()
        assert next_forming is not None
        assert next_forming.ts == T0 + timedelta(minutes=1)
        assert next_forming.final is False
        assert next_forming.open == Price(Decimal("3510"))

    def test_ohlcv_volume_delta_and_oi_across_multiple_ticks(self) -> None:
        agg = BarAggregator("rb", 1)
        for sec, price, volume, oi in (
            (0, "3500", "100", "1000"),
            (10, "3520", "104", "1010"),
            (20, "3490", "106", "1005"),
            (30, "3510", "108", "1008"),
        ):
            assert agg.on_tick(tick(T0 + timedelta(seconds=sec), price, volume=volume, oi=oi)) is None

        snap = agg.snapshot()
        assert snap is not None
        assert (snap.open, snap.high, snap.low, snap.close) == (
            Price(Decimal("3500")),
            Price(Decimal("3520")),
            Price(Decimal("3490")),
            Price(Decimal("3510")),
        )
        assert snap.volume == Quantity(Decimal("8"))  # 108 - 100（周期累计量差值）
        assert snap.open_interest == Quantity(Decimal("1008"))  # 期末存量

        closed = agg.on_tick(tick(T0 + timedelta(minutes=1), "3505", volume="109", oi="1009"))
        assert closed is not None
        assert closed.final is True
        assert (closed.open, closed.high, closed.low, closed.close) == (
            Price(Decimal("3500")),
            Price(Decimal("3520")),
            Price(Decimal("3490")),
            Price(Decimal("3510")),
        )
        assert closed.volume == Quantity(Decimal("8"))
        assert closed.open_interest == Quantity(Decimal("1008"))


class TestOutOfOrderAndReplay:
    def test_duplicate_tick_does_not_close_or_double_count(self) -> None:
        """同一 tick 重发不闭合周期，也不重复计入成交量。"""
        agg = BarAggregator("rb", 1)
        assert agg.on_tick(tick(T0, "3500", volume="100", oi="10")) is None
        assert agg.on_tick(tick(T0, "3500", volume="100", oi="10")) is None
        snap = agg.snapshot()
        assert snap is not None
        assert snap.volume == Quantity(Decimal("0"))

        assert agg.on_tick(tick(T0 + timedelta(seconds=30), "3502", volume="102", oi="11")) is None
        closed = agg.on_tick(tick(T0 + timedelta(minutes=1), "3504", volume="103", oi="12"))
        assert closed is not None
        assert closed.ts == T0
        assert closed.volume == Quantity(Decimal("2"))

    def test_out_of_order_tick_keeps_arrival_order_behavior(self) -> None:
        """冻结现状：晚到的旧 ts tick 会先闭合当前周期，再回退到旧桶。

        本用例不改变聚合语义，只锁定当前行为。上游 replay 必须按 ts 升序
        去重后再喂入，否则会产生时间倒退的闭合 bar（见验收报告限制项）。
        """
        agg = BarAggregator("rb", 1)
        assert agg.on_tick(tick(T0, "3500", volume="100", oi="10")) is None
        closed = agg.on_tick(tick(T0 + timedelta(minutes=1), "3510", volume="103", oi="11"))
        assert closed is not None
        assert closed.ts == T0

        late = agg.on_tick(tick(T0 + timedelta(seconds=30), "3490", volume="102", oi="10"))
        assert late is not None
        assert late.ts == T0 + timedelta(minutes=1)

        snap = agg.snapshot()
        assert snap is not None
        assert snap.ts == T0
        assert snap.close == Price(Decimal("3490"))

    def test_replay_after_disconnect_gap_fills_contiguous_bars(self) -> None:
        """断线后按 ts 升序 replay 补齐缺口：bar 时间连续，量按累计量差值计算。"""
        agg = BarAggregator("rb", 1)
        # 断线前已收到 09:30:00 / 09:30:20
        assert agg.on_tick(tick(T0, "3500", volume="100", oi="500")) is None
        assert agg.on_tick(tick(T0 + timedelta(seconds=20), "3502", volume="102", oi="501")) is None

        # 09:33 恢复连接后 replay 补齐 09:30:40 → 09:33:00（升序）
        closed: list[Bar] = []
        for sec, price, volume, oi in (
            (40, "3504", "104", "502"),
            (60, "3506", "106", "503"),
            (90, "3508", "108", "504"),
            (120, "3510", "110", "505"),
            (150, "3512", "112", "506"),
            (180, "3514", "114", "507"),
        ):
            bar = agg.on_tick(tick(T0 + timedelta(seconds=sec), price, volume=volume, oi=oi))
            if bar is not None:
                closed.append(bar)
        tail = agg.flush()
        assert tail is not None
        closed.append(tail)

        assert [bar.ts for bar in closed] == [T0 + timedelta(minutes=i) for i in range(4)]
        assert [bar.volume for bar in closed] == [
            Quantity(Decimal("4")),  # 104 - 100
            Quantity(Decimal("2")),  # 108 - 106
            Quantity(Decimal("2")),  # 112 - 110
            Quantity(Decimal("0")),  # 周期内只有首 tick
        ]
        assert [bar.open for bar in closed] == [
            Price(Decimal("3500")),
            Price(Decimal("3506")),
            Price(Decimal("3510")),
            Price(Decimal("3514")),
        ]
        assert [bar.open_interest for bar in closed] == [
            Quantity(Decimal("502")),
            Quantity(Decimal("504")),
            Quantity(Decimal("506")),
            Quantity(Decimal("507")),
        ]
        assert all(bar.final is True for bar in closed)


class TestTickCoverage:
    """2026-11-16 review：启动基准 quote 不得单独产生 tick final。"""

    def test_seed_tick_alone_is_not_valid_coverage(self) -> None:
        """重启时唯一一条基准 quote：可建 forming 基准，但覆盖不足以 flush。"""
        agg = BarAggregator("rb", 1)
        closed = agg.on_tick(tick(T0, "3500", volume="100", oi="10"), seed=True)
        assert closed is None
        coverage = agg.tick_coverage()
        assert coverage.seeded is True
        assert coverage.ticks == 0
        assert not coverage.is_valid()
        # 展示仍可：forming 不受覆盖门槛影响
        snapshot = agg.snapshot()
        assert snapshot is not None and snapshot.final is False

    def test_two_live_ticks_are_valid_coverage(self) -> None:
        """2 个实时 tick（>= MIN_TICK_COVERAGE）才算明确覆盖、允许 flush。"""
        agg = BarAggregator("rb", 1)
        agg.on_tick(tick(T0, "3500", volume="100", oi="10"), seed=True)
        agg.on_tick(tick(T0 + timedelta(seconds=1), "3501", volume="101", oi="11"))
        assert not agg.tick_coverage().is_valid()

        agg.on_tick(tick(T0 + timedelta(seconds=2), "3502", volume="102", oi="12"))
        coverage = agg.tick_coverage()
        assert coverage.ticks == 2
        assert coverage.is_valid()
        bar = agg.flush()
        assert bar is not None and bar.close == Price(Decimal("3502"))

    def test_crossing_keeps_previous_bucket_coverage(self) -> None:
        """跨桶后当前桶覆盖已重置，旧桶覆盖由 last_closed_coverage 取回。"""
        agg = BarAggregator("rb", 1)
        agg.on_tick(tick(T0, "3500", volume="100", oi="10"), seed=True)
        agg.on_tick(tick(T0 + timedelta(seconds=1), "3501", volume="101", oi="11"))
        agg.on_tick(tick(T0 + timedelta(seconds=2), "3502", volume="102", oi="12"))
        closed = agg.on_tick(tick(T0 + timedelta(minutes=1), "3503", volume="103", oi="13"))
        assert closed is not None and closed.ts == T0
        assert agg.last_closed_coverage() is not None
        assert agg.last_closed_coverage().is_valid()
        # 新桶重新计数
        assert agg.tick_coverage().ticks == 1
