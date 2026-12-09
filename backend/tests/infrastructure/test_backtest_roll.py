"""内置回测换月事件（R-11.13）：RollBook 游标、合约归一、成本与不变量。

覆盖：
- 换月次数 = 区间事件数，日期/合约与事件源逐条对齐；
- 价差只进 PnL（old_price 平旧 / new_price 开新），不进 roll_cost；
- 换月当根 last_prices 置 new_price，无单根假盈亏；
- 非月份合约归一 ``{symbol}9999``（rbl8 / rb2701 混杂）；
- 同品种单合约不变量违反时拒绝并记风险，不抛 InvariantViolationError；
- 同一事件先平后开（稳定排序）；
- rb 1m 全历史（17 万+ 根）跑通。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.roll import (
    RollBook,
    RollEvent,
    RollVerdict,
    normalize_contracts,
)
from futures_trading.trading.application.strategy.backtest.engine import (
    BacktestConfig,
    BacktestEngine,
)
from futures_trading.trading.application.strategy.backtest.runner import run_backtest
from futures_trading.trading.application.strategy.signals import SignalGenerator
from futures_trading.trading.domain.model.order import Order, OrderStatus
from futures_trading.trading.domain.model.signal import Signal
from futures_trading.trading.domain.model.strategy import StrategyType
from futures_trading.trading.infrastructure.backtest.backtest_broker import BacktestBroker
from futures_trading.trading.infrastructure.backtest.market_data import BacktestMarketData
from futures_trading.trading.infrastructure.market_data.parquet_store import load_bars
from tests.support.cost import legacy_cost_model

BASE = datetime(2026, 1, 5, 9, 0)
SYMBOL = "rb"
LABEL = "rb9999"


DAY0 = datetime(2026, 1, 5, 9, 0)  # 前一交易日（提供换月前最后一根 close）
DAY1 = datetime(2026, 1, 6, 9, 0)  # 换月日日盘首根（= 事件 ts）
DAY2 = datetime(2026, 1, 7, 9, 0)


class _NoSignal(SignalGenerator):
    def on_bar(self, _bars, _instance, _ts):  # noqa: ANN001, ANN201
        return []


def _bar_at(
    ts: datetime,
    close: str,
    contract: str = LABEL,
    *,
    open_price: str | None = None,
) -> Bar:
    price = Decimal(close)
    opened = Decimal(open_price) if open_price is not None else price
    return Bar(
        symbol=SYMBOL,
        interval_minutes=1,
        ts=ts,
        open=opened,
        high=max(opened, price) + Decimal("2"),
        low=min(opened, price) - Decimal("2"),
        close=price,
        volume=Quantity(Decimal("100")),
        contract=contract,
    )


def _bar(index: int, close: str, contract: str = LABEL) -> Bar:
    return _bar_at(BASE + timedelta(minutes=index), close, contract)


def _session(
    day: datetime,
    closes: list[str],
    *,
    contract: str = LABEL,
    open_price: str | None = None,
) -> list[Bar]:
    """某交易日从 day 起连续 1m bar；首根 open 可单独指定（换月拼接根）。"""
    return [
        _bar_at(
            day + timedelta(minutes=index),
            close,
            contract,
            open_price=open_price if index == 0 else None,
        )
        for index, close in enumerate(closes)
    ]


def _event(ts: datetime, old: str, new: str, old_price: str, new_price: str) -> RollEvent:
    return RollEvent(
        symbol=SYMBOL,
        ts=ts,
        old_contract=old,
        new_contract=new,
        old_price=Decimal(old_price),
        new_price=Decimal(new_price),
        verified=True,
    )


def _book(*events: RollEvent) -> RollBook:
    return RollBook({SYMBOL: list(events)})


def _engine(
    bars: list[Bar],
    *,
    roll_book: RollBook | None = None,
    cap: str | None = None,
    roll_adjust: str = "ratio",
) -> BacktestEngine:
    instrument = get_instrument(SYMBOL)
    cost_model = legacy_cost_model()
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=(SYMBOL,),
        params={},
        cost_model=cost_model,
        interval="1m",
        roll_book=roll_book,
        roll_adjust=roll_adjust,
        position_cap_per_symbol=Quantity(Decimal(cap)) if cap is not None else None,
    )
    broker = BacktestBroker(
        initial_capital=Decimal("1000000"),
        cost_model=cost_model,
        instruments={SYMBOL: instrument},
    )
    engine = BacktestEngine(
        config,
        BacktestMarketData({SYMBOL: bars}),
        broker,
        {SYMBOL: instrument},
    )
    engine.generator = _NoSignal()
    return engine


def _seed(engine: BacktestEngine, quantity: str, price: str, contract: str = LABEL) -> None:
    """预置旧仓（broker + instance 两份账本同步）。"""
    order = Order(
        order_id="seed-open",
        idempotency_key="seed-open",
        instance_id=engine.instance.instance_id,
        contract=contract,
        symbol=SYMBOL,
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Quantity(Decimal(quantity)),
        price_type=PriceType.MARKET,
    )
    engine.broker.force_fill(order, order.quantity, Price(Decimal(price)), BASE)
    engine._fills.apply_fills([order])  # noqa: SLF001 - 测试需同步 instance 账本


class TestRollBookLookup:
    def test_uppercase_key_fallback(self) -> None:
        """81 品种中 29 个大写 key：先精确、未命中再大小写不敏感兜底。"""
        events = {
            "AP": [
                RollEvent(
                    symbol="AP",
                    ts=BASE,
                    old_contract="AP601",
                    new_contract="AP605",
                    old_price=Decimal("7000"),
                    new_price=Decimal("7100"),
                )
            ]
        }
        book = RollBook(events)
        assert [event.new_contract for event in book.events("ap")] == ["AP605"]
        assert book.has_symbol("ap") is True
        assert book.has_symbol("AP") is True
        assert book.stats(["ap"])["roll_count"] == 1

    def test_exact_match_wins_over_case_fallback(self) -> None:
        lower = _event(BASE, "rb2501", "rb2505", "3000", "3010")
        upper = _event(BASE, "rb2601", "rb2605", "3100", "3110")
        book = RollBook({"rb": [lower], "RB": [upper]})
        assert [event.old_contract for event in book.events("rb")] == ["rb2501"]
        assert [event.old_contract for event in book.events("RB")] == ["rb2601"]

    def test_within_preserves_symbol_presence(self) -> None:
        """区间内 0 条 ≠ 该品种无事件数据（F6 两种文案）。"""
        book = _book(_event(datetime(2025, 12, 5, 9, 0), "rb2501", "rb2505", "3270", "3330"))
        scoped = book.within(datetime(2026, 1, 1).date(), None)
        assert scoped.events(SYMBOL) == []
        assert scoped.has_symbol(SYMBOL) is True
        assert scoped.stats([SYMBOL])["roll_count"] == 0


class TestWithinTradingDayScope:
    """P0 回归锁（B-8 评审复核）：within() 裁剪口径 = 事件所属交易日。

    夜盘品种事件 ts = 换月前一自然日 21:00，trading_day_of 归属换月
    交易日；旧实现按 ts.date() 自然日裁剪：start_date = 换月交易日时
    误裁事件（区间漏平移、adj 缺 gap），end_date = 换月前一交易日时反向
    多含一条。
    """

    # 2026-01-05 周一 / 01-06 周二（conftest 假日历下均为交易日）
    NIGHT_TS = datetime(2026, 1, 5, 21, 0)  # 属周二交易日

    def _book(self) -> RollBook:
        return _book(_event(self.NIGHT_TS, "rb2501", "rb2505", "3270", "3330"))

    def test_start_on_roll_trading_day_keeps_night_event(self) -> None:
        """start_date=周二：事件按交易日保留（旧码自然日裁剪 FAIL）且 gap 可用。"""
        scoped = self._book().within(datetime(2026, 1, 6).date(), None)
        assert scoped.stats([SYMBOL])["roll_count"] == 1
        # 漏平移修复：换月交易日前一根 bar（td 周一 < 事件 td 周二）仍 +gap，
        # 后复权连续。
        pre_roll = _bar_at(datetime(2026, 1, 5, 9, 0), "3270")
        adjusted = scoped.adjust_bars([pre_roll], mode="difference")
        assert adjusted[0].close == Decimal("3330")
        assert adjusted[0].adj is True

    def test_end_before_roll_trading_day_excludes_night_event(self) -> None:
        """end_date=换月前一交易日：事件 td 周二 > end，不进入（旧码误含）。"""
        scoped = self._book().within(None, datetime(2026, 1, 5).date())
        assert scoped.stats([SYMBOL])["roll_count"] == 0
        # 裁剪不丢“品种有事件数据”信息（F6 文案分流）。
        assert scoped.has_symbol(SYMBOL) is True


class TestNormalizeContracts:
    def test_mixed_main_continuous_becomes_symbol_9999(self) -> None:
        bars = [_bar(0, "3000", "rbl8"), _bar(1, "3001", "rb2701"), _bar(2, "3002", "RB2701")]
        normalized = normalize_contracts({SYMBOL: bars})
        assert {bar.contract for bar in normalized[SYMBOL]} == {LABEL}

    def test_single_month_contract_is_kept_and_lowercased(self) -> None:
        normalized = normalize_contracts({SYMBOL: [_bar(0, "3000", "RB2510")]})
        assert normalized[SYMBOL][0].contract == "rb2510"

    def test_multiple_month_contracts_across_ts_become_symbol_9999(self) -> None:
        """跨 ts 多月份是真实换月序列：统一为单标签，不丢 bar、不 fail。"""
        normalized = normalize_contracts(
            {SYMBOL: [_bar(0, "3000", "rb2510"), _bar(1, "3001", "rb2605")]}
        )
        assert {bar.contract for bar in normalized[SYMBOL]} == {LABEL}
        assert [bar.ts for bar in normalized[SYMBOL]] == [
            BASE,
            BASE + timedelta(minutes=1),
        ]

    def test_multiple_month_contracts_same_ts_fail_closed(self) -> None:
        """同一 ts 出现两个月份合约 → 数据错误 fail-closed。"""
        with pytest.raises(ValidationError, match="多个月份合约"):
            normalize_contracts(
                {SYMBOL: [_bar(0, "3000", "rb2510"), _bar(0, "3001", "rb2605")]}
            )


class TestUppercaseEventFileKey:
    """B-2：事件文件 29 个大写 key 对用户小写 symbol 的内置路径复核。"""

    def test_uppercase_key_matches_lowercase_symbol(self) -> None:
        event = replace(
            _event(DAY1, "rb2501", "rb2505", "3000", "3020"), symbol="RB"
        )
        bars = [
            *_session(DAY0, ["3000", "3000"]),
            *_session(DAY1, ["3020"], open_price="3020"),
        ]
        book = RollBook({"RB": [event]})
        engine = _engine(bars, roll_book=book)
        _seed(engine, "1", "3000")
        result = engine.run()

        assert len(result.roll_events) == 1
        assert result.roll_events[0]["status"] == "EXECUTED"
        # 内置协调器按循环 symbol（小写）处理，报告不透出事件文件原始大写 key。
        assert result.roll_events[0]["symbol"] == "rb"
        assert any(
            str(trade["order_id"]).startswith("ROLL-O-")
            for trade in result.trades
        )

        # stats/has_symbol 也必须经 _key_for 命中大写 key（报告三态）。
        report = run_backtest(
            engine.config,
            {SYMBOL: bars},
            {SYMBOL: get_instrument(SYMBOL)},
            run_id="upper-key",
        )
        assert report.config["roll_count"] == 1
        assert report.config["roll_status"] == "APPLIED"
        assert report.config["roll_applicable"] is True


class TestRollEventCursor:
    def test_roll_count_equals_events_and_dates_align(self) -> None:
        events = [
            _event(DAY1, "rb2501", "rb2505", "3000", "3020"),
            _event(DAY2, "rb2505", "rb2510", "3020", "3050"),
        ]
        bars = [
            *_session(DAY0, ["3000", "3000"]),
            *_session(DAY1, ["3020"], open_price="3020"),
            *_session(DAY2, ["3050"], open_price="3050"),
        ]
        engine = _engine(bars, roll_book=_book(*events))
        _seed(engine, "1", "3000")
        result = engine.run()

        assert len(result.roll_events) == 2
        assert [row["ts"] for row in result.roll_events] == [
            event.ts.isoformat() for event in events
        ]
        assert [row["exec_ts"] for row in result.roll_events] == [
            DAY1.isoformat(),
            DAY2.isoformat(),
        ]
        assert [row["old_contract"] for row in result.roll_events] == ["rb2501", "rb2505"]
        assert [row["new_contract"] for row in result.roll_events] == ["rb2505", "rb2510"]
        assert all(row["status"] == "EXECUTED" for row in result.roll_events)
        assert result.risk_events == []

    def test_report_counts_events_even_without_position(self) -> None:
        events = [
            _event(DAY1, "rb2501", "rb2505", "3000", "3020"),
            _event(DAY2, "rb2505", "rb2510", "3020", "3050"),
        ]
        bars = [
            *_session(DAY0, ["3000"]),
            *_session(DAY1, ["3000"]),
            *_session(DAY2, ["3000"]),
        ]
        report = run_backtest(
            _engine(bars, roll_book=_book(*events)).config,
            {SYMBOL: bars},
            {SYMBOL: get_instrument(SYMBOL)},
            run_id="roll-count",
        )
        assert report.config["roll_count"] == 2
        assert report.config["roll_executed_count"] == 0
        assert [row["status"] for row in report.config["roll_events"]] == [
            "SKIPPED_NO_POSITION",
            "SKIPPED_NO_POSITION",
        ]
        assert report.config["roll_applicable"] is True
        assert report.config["roll_status"] == "APPLIED"

    def test_no_event_data_is_not_applicable(self) -> None:
        bars = [_bar(i, "3000") for i in range(3)]
        report = run_backtest(
            _engine(bars).config,
            {SYMBOL: bars},
            {SYMBOL: get_instrument(SYMBOL)},
            run_id="no-roll-data",
        )
        assert report.config["roll_applicable"] is False
        assert report.config["roll_status"] == "NOT_APPLICABLE"
        assert report.config["roll_reason"] == "NO_EVENT_DATA"
        assert report.config["roll_count"] == 0

    def test_empty_range_reports_zero_events_in_range(self) -> None:
        bars = [_bar(i, "3000") for i in range(3)]
        book = _book(
            _event(datetime(2025, 12, 5, 9, 0), "rb2501", "rb2505", "3270", "3330")
        ).within(datetime(2026, 1, 1).date(), None)
        report = run_backtest(
            _engine(bars, roll_book=book).config,
            {SYMBOL: bars},
            {SYMBOL: get_instrument(SYMBOL)},
            run_id="empty-range",
        )
        assert report.config["roll_applicable"] is True
        assert report.config["roll_count"] == 0
        assert report.config["roll_reason"] == "NO_EVENT_IN_RANGE"

    def test_period_is_derived_from_interval(self) -> None:
        bars = [_bar(i, "3000") for i in range(3)]
        report = run_backtest(
            _engine(bars).config,
            {SYMBOL: bars},
            {SYMBOL: get_instrument(SYMBOL)},
            run_id="period",
        )
        assert report.config["period"] == "1m"
        assert report.config["execution_interval"] == "1m"
        assert report.config["signal_intervals"] == ["1m"]


class TestContractChangeIsNotARollSignal:
    def test_contract_change_alone_does_not_trigger_roll(self) -> None:
        """M-1：旧逻辑已删除——bar.contract 变化本身不产生任何换月/成交。"""
        bars = [_bar(i, "3000", "rb2510" if i < 2 else "rb2605") for i in range(4)]
        engine = _engine(bars, roll_book=_book())
        result = engine.run()

        assert result.roll_events == []
        assert result.trades == []
        assert result.risk_events == []


class TestRollCostAndPnl:
    def test_gap_goes_to_pnl_not_roll_cost(self) -> None:
        """成本只含两腿手续费；basis 由真实平旧/开新自然进 PnL。"""
        event = _event(DAY1, "rb2501", "rb2505", "3000", "3020")
        bars = [
            *_session(DAY0, ["3000", "3000"]),
            *_session(DAY1, ["3020", "3020"], open_price="3020"),
        ]
        engine = _engine(bars, roll_book=_book(event))
        _seed(engine, "2", "2980")  # 成本 2980 → 平旧 3000 兑现 20×10×2
        result = engine.run()

        row = result.roll_events[0]
        # 2 手 × 平旧 + 开新 × 10 元/手 = 40；不含 20 点 basis（400 元）。
        assert Decimal(str(row["cost"])) == Decimal("40")
        assert Decimal(str(row["basis"])) == Decimal("20")
        assert row["price_source"] == "bars"
        assert Decimal(str(row["old_price"])) == Decimal("3000")
        assert Decimal(str(row["new_price"])) == Decimal("3020")
        # basis 已通过平旧成交兑现：平仓腿 pnl = (3000-2980)*10*2 = 400。
        close_trade = next(
            trade for trade in result.trades if str(trade["order_id"]).startswith("ROLL-C-")
        )
        assert Decimal(str(close_trade["pnl"])) == Decimal("400")
        # 期末权益 = 初始 + 价差 400 − 手续费（seed 20 + roll 40）。
        assert Decimal(result.final_equity) == Decimal("1000000") + Decimal("400") - Decimal("60")

    def test_report_gap_not_counted_in_roll_cost(self) -> None:
        event = _event(DAY1, "rb2501", "rb2505", "3000", "3020")
        bars = [
            *_session(DAY0, ["3000"]),
            *_session(DAY1, ["3020"], open_price="3020"),
        ]
        report = run_backtest(
            _engine(bars, roll_book=_book(event)).config,
            {SYMBOL: bars},
            {SYMBOL: get_instrument(SYMBOL)},
            run_id="gap",
        )
        assert Decimal(str(report.config["cost"]["roll_cost"])) == Decimal("0")
        # 空仓跳过不产生 basis 损益；逐事件 basis 仍保留供核对。
        assert Decimal(str(report.config["roll_gap"])) == Decimal("0")
        assert report.config["roll_events"][0]["basis"] == "20"

    def test_roll_bar_has_no_mark_to_market_spike(self) -> None:
        """换月根只扣两腿手续费，不出现 ≈ basis×qty×multiplier 的单根跳变。"""
        event = _event(DAY1, "rb2501", "rb2505", "3000", "3020")
        bars = [
            *_session(DAY0, ["3000", "3000", "3000"]),
            *_session(DAY1, ["3020", "3020"], open_price="3020"),
        ]
        engine = _engine(bars, roll_book=_book(event))
        _seed(engine, "2", "3000")
        result = engine.run()

        curve = dict(result.equity_curve)
        # equity_curve 的键是收盘时刻：换月根（DAY1 09:00）收于 09:01。
        roll_close = DAY1 + timedelta(minutes=1)
        before_close = DAY0 + timedelta(minutes=3)  # 上一交易日最后一根收盘
        # 当根只扣两腿手续费 40；若旧仓被新价 mark 12 小时再按旧价平，
        # 会记 −400 的假盈亏（basis 20 × 10 × 2）。
        assert curve[roll_close] == curve[before_close] - Decimal("40")
        assert curve[roll_close] != curve[before_close] - Decimal("440")

    def test_roll_orders_close_before_open(self) -> None:
        event = _event(DAY1, "rb2501", "rb2505", "3000", "3020")
        bars = [
            *_session(DAY0, ["3000", "3000"]),
            *_session(DAY1, ["3020"], open_price="3020"),
        ]
        engine = _engine(bars, roll_book=_book(event))
        _seed(engine, "1", "3000")
        result = engine.run()

        offsets = [
            str(trade["offset"])
            for trade in result.trades
            if str(trade["order_id"]).startswith(("ROLL-C-", "ROLL-O-"))
        ]
        # 换月落在新交易日首根：旧仓已日切为昨仓 → CLOSE_YESTERDAY。
        assert offsets.index("CLOSE_YESTERDAY") < offsets.index("OPEN")
        assert result.roll_events[0]["status"] == "EXECUTED"

    def test_apply_fills_sorts_open_after_close(self) -> None:
        """防御：即便调用方把 OPEN 排在 CLOSE 前，也先平后开。"""
        engine = _engine([_bar(0, "3000")])
        _seed(engine, "1", "3000")
        close_order = Order(
            order_id="manual-close",
            idempotency_key="manual-close",
            instance_id=engine.instance.instance_id,
            contract=LABEL,
            symbol=SYMBOL,
            direction=Direction.SHORT,
            offset=Offset.CLOSE,
            quantity=Quantity(Decimal("1")),
            price_type=PriceType.MARKET,
        )
        open_order = Order(
            order_id="manual-open",
            idempotency_key="manual-open",
            instance_id=engine.instance.instance_id,
            contract=LABEL,
            symbol=SYMBOL,
            direction=Direction.LONG,
            offset=Offset.OPEN,
            quantity=Quantity(Decimal("1")),
            price_type=PriceType.MARKET,
        )
        engine.broker.force_fill(close_order, close_order.quantity, Price(Decimal("3010")), BASE)
        engine.broker.force_fill(open_order, open_order.quantity, Price(Decimal("3020")), BASE)
        engine._fills.apply_fills([open_order, close_order])  # noqa: SLF001

        position = engine.instance.positions.get(LABEL)
        assert position is not None
        assert position.quantity == Decimal("1")
        assert position.avg_price == Decimal("3020")
        assert engine.instance.daily_pnl == Decimal("100")


class TestSingleContractInvariant:
    def test_mid_series_label_switch_is_rejected(self) -> None:
        """未归一中途切真实合约 → 拒绝换月并记风险，不抛异常。"""
        event = _event(DAY1, "rb2501", "rb2505", "3000", "3020")
        bars = [
            *_session(DAY0, ["3000", "3000"]),
            *_session(DAY1, ["3020", "3020"], contract="rb2605", open_price="3020"),
        ]
        engine = _engine(bars, roll_book=_book(event))
        _seed(engine, "1", "3000")
        result = engine.run()

        assert result.roll_events[0]["status"] == "REJECTED"
        assert "CONTRACT_CONFLICT" in result.roll_events[0]["blocked_reasons"]
        assert [row["code"] for row in result.risk_events] == ["CONTRACT_CONFLICT"]
        assert set(engine.instance.positions) == {LABEL}

    def test_open_on_second_contract_is_refused(self) -> None:
        """同品种已有持仓时，另一个合约标签的 OPEN 拒绝入账（INV-4）。"""
        engine = _engine([_bar(0, "3000")])
        _seed(engine, "1", "3000", contract="rb2510")
        order = Order(
            order_id="other-open",
            idempotency_key="other-open",
            instance_id=engine.instance.instance_id,
            contract="rb2605",
            symbol=SYMBOL,
            direction=Direction.LONG,
            offset=Offset.OPEN,
            quantity=Quantity(Decimal("1")),
            price_type=PriceType.MARKET,
        )
        engine.broker.force_fill(order, order.quantity, Price(Decimal("3000")), BASE)
        engine._fills.apply_fills([order])  # noqa: SLF001

        assert "rb2605" not in engine.instance.positions
        assert [row["code"] for row in engine._risk_events] == ["CONTRACT_CONFLICT"]  # noqa: SLF001


class TestOppositeOpenFailsClosed:
    """设计 A-3：反向 OPEN 在撮合层拒单，broker/instance 账本不分叉。"""

    def test_direct_engine_reverse_open_is_rejected(self) -> None:
        engine = _engine([_bar(0, "3000"), _bar(1, "3000")])
        _seed(engine, "1", "3000")
        engine.broker.submit(
            OrderCommand(
                instance_id=engine.instance.instance_id,
                contract=LABEL,
                symbol=SYMBOL,
                direction=Direction.SHORT,
                offset=Offset.OPEN,
                quantity=Quantity(Decimal("1")),
                price_type=PriceType.MARKET,
            )
        )
        result = engine.run()

        key = (engine.instance.instance_id, LABEL)
        broker_position = engine.broker.positions[key]
        instance_position = engine.instance.positions[LABEL]
        assert broker_position.is_flat() is False
        assert broker_position.direction is Direction.LONG
        assert broker_position.quantity == instance_position.quantity == Decimal("1")
        assert instance_position.direction is Direction.LONG
        assert engine.broker.opposite_position_rejects == 1
        assert [row["code"] for row in result.risk_events] == ["OPPOSITE_POSITION"]

    def test_force_fill_reverse_open_is_rejected(self) -> None:
        engine = _engine([_bar(0, "3000")])
        _seed(engine, "1", "3000")
        order = Order(
            order_id="reverse-open",
            idempotency_key="reverse-open",
            instance_id=engine.instance.instance_id,
            contract=LABEL,
            symbol=SYMBOL,
            direction=Direction.SHORT,
            offset=Offset.OPEN,
            quantity=Quantity(Decimal("1")),
            price_type=PriceType.MARKET,
        )
        engine.broker.force_fill(order, order.quantity, Price(Decimal("2900")), BASE)
        engine._fills.apply_fills([order])  # noqa: SLF001

        key = (engine.instance.instance_id, LABEL)
        broker_position = engine.broker.positions[key]
        instance_position = engine.instance.positions[LABEL]
        assert order.status is OrderStatus.REJECTED
        assert order.reject_reason == "OPPOSITE_POSITION"
        assert broker_position.direction is Direction.LONG
        assert broker_position.quantity == instance_position.quantity == Decimal("1")
        assert engine.instance.positions.get(LABEL) is instance_position


class TestNoRollDataSource:
    def test_missing_event_file_is_not_silent_not_applicable(self, tmp_path: Path) -> None:
        bars = [_bar(i, "3000") for i in range(3)]
        book = RollBook.load(tmp_path / "absent-roll-events.json")
        report = run_backtest(
            _engine(bars, roll_book=book).config,
            {SYMBOL: bars},
            {SYMBOL: get_instrument(SYMBOL)},
            run_id="no-roll-source",
        )
        assert report.config["roll_applicable"] is False
        assert report.config["roll_status"] == "UNAVAILABLE"
        assert report.config["roll_reason"] == "NO_ROLL_DATA"


class TestRollExecTiming:
    """M-3：换月在该事件所属交易日的首根 bar 执行，价取自主连 bar 序列。"""

    NIGHT = datetime(2026, 1, 5, 21, 0)  # 夜盘首根，归属交易日 2026-01-06

    def test_night_session_rolls_at_2100_on_previous_calendar_day(self) -> None:
        """事件 ts=09:00 只做校验；主连在夜盘 21:00 拼接 → 执行根是 21:00。"""
        event = _event(DAY1, "rb2501", "rb2505", "3127", "3171")
        bars = [
            _bar_at(datetime(2026, 1, 5, 14, 59), "3123"),
            _bar_at(self.NIGHT, "3171", open_price="3171"),
            _bar_at(DAY1, "3180", open_price="3175"),
        ]
        engine = _engine(bars, roll_book=_book(event))
        _seed(engine, "1", "3100")
        row = engine.run().roll_events[0]

        assert row["status"] == "EXECUTED"
        assert row["exec_ts"] == self.NIGHT.isoformat()
        # 平旧 = 前一根 close（3123），开新 = 本根 open（3171），basis = 48。
        assert Decimal(str(row["old_price"])) == Decimal("3123")
        assert Decimal(str(row["new_price"])) == Decimal("3171")
        assert Decimal(str(row["basis"])) == Decimal("48")
        # 事件价 3127 与 bar 价 3123 差 4 点：只记录偏差，不判 mismatch。
        assert row["event_price_diff"]["old"] == -4.0
        assert row["event_price_diff"]["new"] == 0.0
        assert row["event_price_diff_pct"]["old"] == round(-4 / 3127, 4)
        assert row.get("price_check") != "suspicious"

    def test_roll_uses_first_bar_not_event_timestamp(self) -> None:
        """事件 09:00 之前的 bar 不得提前换月；执行根固定为当日首根。"""
        event = _event(DAY1, "rb2501", "rb2505", "3000", "3020")
        bars = [
            *_session(DAY0, ["3000", "3000"]),
            *_session(DAY1, ["3020", "3020"], open_price="3020"),
        ]
        engine = _engine(bars, roll_book=_book(event))
        _seed(engine, "1", "3000")
        result = engine.run()

        assert result.roll_events[0]["exec_ts"] == DAY1.isoformat()
        # 昨日 2 根 bar 上没有任何换月成交。
        roll_ts = {
            trade["ts"]
            for trade in result.trades
            if str(trade["order_id"]).startswith(("ROLL-C-", "ROLL-O-"))
        }
        assert roll_ts == {DAY1}
    def test_flat_on_first_bar_skips_once(self) -> None:
        """该交易日首根无持仓 → 跳过一次，不在同日后续 bar 重试。"""
        event = _event(DAY1, "rb2501", "rb2505", "3000", "3020")
        bars = [
            *_session(DAY0, ["3000"]),
            *_session(DAY1, ["3020", "3030", "3040"], open_price="3020"),
        ]
        engine = _engine(bars, roll_book=_book(event))
        result = engine.run()

        assert [row["status"] for row in result.roll_events] == ["SKIPPED_NO_POSITION"]
        assert result.trades == []


FULL_HISTORY = 170_000


class TestFullHistoryOneMinute:
    def test_rb_full_history_1m_does_not_crash(
        self, _trading_calendar_cache: Path
    ) -> None:
        # 1m 全历史起于 2024-10；conftest 的测试日历默认只覆盖 2025-2027，
        # 这里仅为本用例补 2024，避免“日历不覆盖”掩盖换月本身的问题。
        from futures_trading.common import trading_calendar

        payload = json.loads(_trading_calendar_cache.read_text(encoding="utf-8"))
        payload["holidays"] = sorted(
            {*payload.get("holidays", []), "2024-01-01", "2024-05-01"}
            | {f"2024-02-{day:02d}" for day in range(12, 17)}
            | {f"2024-10-{day:02d}" for day in range(1, 8)}
        )
        _trading_calendar_cache.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        trading_calendar.reset_cache()
        bars = load_bars(SYMBOL, "1m")
        if not bars:
            pytest.skip("rb 1m 行情不存在（数据目录未挂载）")
        book = RollBook.load(
            Path(__file__).resolve().parents[2] / "data" / "roll_events_validated.json"
        )
        report = run_backtest(
            _engine(bars[:1], roll_book=book).config,
            {SYMBOL: bars},
            {SYMBOL: get_instrument(SYMBOL)},
            run_id="rb-1m-full",
        )

        assert len(bars) >= FULL_HISTORY
        assert report.equity_curve  # 跑完全历史
        assert report.config["roll_count"] == len(book.events(SYMBOL))
        rows = report.config["roll_events"]
        assert len(rows) == len(book.events(SYMBOL))
        # B-8：事件 ts = 换月交易日首根 bar（rb 有夜盘 → 前一交易日 21:00）。
        # 事件条数/时间以当前 validated 事件源为准，不把 6 条历史样例写死。
        assert [row["ts"] for row in rows] == [
            event.ts.strftime("%Y-%m-%dT%H:%M:%S") for event in book.events(SYMBOL)
        ]
        executed = sum(1 for row in rows if row["status"] == "EXECUTED")
        skipped = sum(1 for row in rows if row["status"] == "SKIPPED_NO_POSITION")
        assert executed + skipped <= len(rows)
        assert report.config["roll_executed_count"] == executed
        assert {row["contract"] for row in report.trades} <= {LABEL}
        # M-3：执行根是事件交易日的首根（rb 有夜盘 → 前一自然日 21:00），
        # 执行价来自主连 bar 序列，事件价只做校验。
        assert all(row["price_source"] == "bars" for row in rows if row["status"] == "EXECUTED")
        last = rows[-1]
        last_event = book.events(SYMBOL)[-1]
        # 不写死某条历史事件：事件源会随 validate 增加换月（如 2026-12-01）。
        # 执行价来自 bars（old_price/new_price），事件价单独记录在 event_*。
        assert last["exec_ts"] == last_event.ts.strftime("%Y-%m-%dT%H:%M:%S")
        assert Decimal(last["event_old_price"]) == last_event.old_price
        assert Decimal(last["event_new_price"]) == last_event.new_price
        assert Decimal(last["basis"]) == (
            Decimal(last["new_price"]) - Decimal(last["old_price"])
        )
        assert Decimal(report.config["roll_gap"]) == sum(
            Decimal(row["basis"]) for row in rows if row["status"] == "EXECUTED"
        )


class _ProbeGenerator(SignalGenerator):
    """INV-ADJ-3 探针：记录每根新 bar 喂给策略的 adj 末值与真实新值。"""

    def __init__(self) -> None:
        self.samples: list[tuple[datetime, Decimal, Decimal]] = []

    def on_bar(self, _bars, _instance, _ts):  # noqa: ANN001, ANN201
        return []

    def on_bars(self, bars, _instance, _ts, new_bars, *, adj_mode="difference"):  # noqa: ANN001, ANN202
        del adj_mode
        for symbol, new_bar in new_bars.items():
            history = bars.get(symbol, [])
            if history:
                self.samples.append(
                    (new_bar.ts, Decimal(history[-1].close), Decimal(new_bar.close))
                )
        return []


class TestRollAdjustSeriesEngine:
    """路 A INV-ADJ-3：内置 engine 的 adj 指标序列与 RollBook.adjust_bars
    逐位一致（CODE 路径直接消费 adjust_bars，同源即一致）；及防混用 fail-fast。
    """

    GAP = Decimal("48")

    def _night_bars(self) -> list[Bar]:
        """夜盘品种换月场景：td 01-05/01-06 旧合约，td 01-07 起新合约。"""
        prices = [
            (datetime(2026, 1, 5, 9, 0), "3100"),
            (datetime(2026, 1, 5, 9, 1), "3101"),
            (datetime(2026, 1, 5, 21, 0), "3110"),
            (datetime(2026, 1, 5, 21, 1), "3111"),
            (datetime(2026, 1, 7, 9, 0), "3159"),
            (datetime(2026, 1, 7, 9, 1), "3160"),
        ]
        return [_bar_at(ts, price) for ts, price in prices]

    def _event(self) -> RollEvent:
        return RollEvent(
            symbol=SYMBOL,
            ts=datetime(2026, 1, 7, 9, 0),
            old_contract="rb2510",
            new_contract="rb2605",
            old_price=Decimal("3111"),
            new_price=Decimal("3159"),
            verified=True,
        )

    def test_engine_adj_series_matches_adjust_bars(self) -> None:
        raw = self._night_bars()
        book = _book(self._event())
        expected = book.adjust_bars(raw, mode="difference")
        # 换月交易日两侧连续：td 01-06 末根 +gap == 换月日首根（差值 0）
        assert Decimal(expected[3].close) == Decimal(expected[4].close)  # adj 连续（差值 0）
        assert Decimal(raw[3].close) + self.GAP == Decimal(expected[4].close)  # raw +gap 后衔接

        engine = _engine(raw, roll_book=book, roll_adjust="difference")
        probe = _ProbeGenerator()
        engine.generator = probe
        engine.run()

        # 喂给 generator 的 adj 序列 == adjust_bars（history 含当前根，逐根齐全）
        assert len(probe.samples) == len(raw)
        for ts, adj_close, raw_close in probe.samples:
            index = next(i for i, bar in enumerate(raw) if bar.ts == ts)
            assert adj_close == Decimal(expected[index].close)
            assert raw_close == Decimal(raw[index].close)
            assert adj_close - raw_close == (
                self.GAP if index < 4 else Decimal("0")
            )

    def test_engine_adj_series_matches_adjust_bars_ratio(self) -> None:
        """ratio 默认（2026-11-27 对齐 TB）：engine adj 序列 == adjust_bars，
        同段内 adj/raw 因子恒定，换月交易日首根阶跃一次且方向 = new/old。"""
        raw = self._night_bars()
        book = _book(self._event())
        expected = book.adjust_bars(raw)  # 默认 ratio
        factor = self._event().new_price / self._event().old_price
        # 同段内因子恒定：旧段（index<4）全部因子一致，新段因子恒 1（真实价）
        assert [Decimal(b.adj_factor) for b in expected[:4]] == [factor] * 4
        assert [Decimal(b.adj_factor) for b in expected[4:]] == [Decimal("1")] * 2
        # 阶跃方向：adj 旧段被放大（new > old 时），换月点连续
        # （factor 乘法有 28 位有效数字舍入残差，连续性按容差断言）
        assert Decimal(expected[3].close) == Decimal(raw[3].close) * factor
        assert abs(Decimal(expected[3].close) - Decimal(expected[4].close)) < Decimal(
            "1e-9"
        )

        engine = _engine(raw, roll_book=book)  # 默认 ratio
        probe = _ProbeGenerator()
        engine.generator = probe
        engine.run()
        assert len(probe.samples) == len(raw)
        for ts, adj_close, raw_close in probe.samples:
            index = next(i for i, bar in enumerate(raw) if bar.ts == ts)
            assert adj_close == Decimal(expected[index].close)
            assert raw_close == Decimal(raw[index].close)

    def test_broker_rejects_adjusted_bar(self) -> None:
        """INV-ADJ-1 fail-fast：复权 bar 不得进入撮合。"""
        raw = self._night_bars()[0]
        adjusted = replace(
            raw,
            open=raw.open + self.GAP,
            high=raw.high + self.GAP,
            low=raw.low + self.GAP,
            close=raw.close + self.GAP,
            adj=True,
        )
        broker = BacktestBroker(
            initial_capital=Decimal("1000000"), cost_model=legacy_cost_model()
        )
        with pytest.raises(ValidationError, match="INV-ADJ-1"):
            broker.on_bar(adjusted)

    def test_engine_rejects_adjusted_market_data(self) -> None:
        """INV-ADJ-1 fail-fast：行情源混入复权 bar（权益/最新价侧）即抛错。"""
        raw = self._night_bars()
        poisoned = [
            replace(bar, adj=True) if index == 2 else bar
            for index, bar in enumerate(raw)
        ]
        engine = _engine(poisoned, roll_book=_book(self._event()))
        with pytest.raises(ValidationError, match="INV-ADJ-1"):
            engine.run()


class _ScriptedSignal(SignalGenerator):
    """按 ts 脚本产出信号（B-6 裁决分支用；只测管线结论，不测指标）。"""

    def __init__(self, script: dict[datetime, list[Direction]]) -> None:
        self.script = script

    def on_bar(  # noqa: ANN001 - 测试桩签名与基类一致
        self,
        bars,  # noqa: ARG002 - 测试桩不消费历史窗口
        instance,
        ts,
    ):
        return [
            Signal(
                instance_id=instance.instance_id,
                symbol=SYMBOL,
                direction=direction,
                ts=ts,
            )
            for direction in self.script.get(ts, [])
        ]


class TestConditionalRollB6:
    """B-6：换月条件换月——最近一根已收信号 bar 的裁决决定平旧是否开新。"""

    def test_verdict_hold_same_direction_executes_atomically(self) -> None:
        """裁决=同向持有 → EXECUTED 双腿同根成交（零空窗）。"""
        events = [_event(DAY1, "rb2501", "rb2505", "3000", "3020")]
        bars = [
            *_session(DAY0, ["3000", "3001"]),
            *_session(DAY1, ["3020"], open_price="3020"),
        ]
        engine = _engine(bars, roll_book=_book(*events))
        _seed(engine, "1", "3000")
        result = engine.run()

        row = result.roll_events[0]
        assert row["status"] == "EXECUTED"
        assert row["verdict_action"] == "HOLD"
        assert row["verdict_direction"] == "LONG"
        assert row["verdict_ts"] is not None
        close_trades = [
            t for t in result.trades if str(t["order_id"]).startswith("ROLL-C-")
        ]
        open_trades = [
            t for t in result.trades if str(t["order_id"]).startswith("ROLL-O-")
        ]
        assert close_trades and open_trades
        # 零空窗：平旧/开新在同一执行根（bar.ts 相同）成交
        assert close_trades[0]["ts"] == open_trades[0]["ts"]
        assert result.risk_events == []

    def test_report_counts_close_only(self) -> None:
        """报告级 roll_close_only_count 单列；roll_status 三态不变。"""
        events = [_event(DAY1, "rb2501", "rb2505", "3000", "3020")]
        bars = [
            *_session(DAY0, ["3000", "3001", "3002"]),
            *_session(DAY1, ["3020"], open_price="3020"),
        ]
        script = {
            DAY0 + timedelta(minutes=1): [Direction.LONG],
            # 换月前最后一根已收信号 bar 反手：平仓挂单在换月执行根开撮合前
            # 仍未成交 → 换月根读到的裁决是 FLAT → CLOSE_ONLY。
            DAY0 + timedelta(minutes=3): [Direction.SHORT],
        }

        def factory(config, market_data, broker, instruments):  # noqa: ANN001
            engine = BacktestEngine(config, market_data, broker, instruments)
            # 先开仓（裁决 HOLD），换月前最后一根已收信号 bar 反手（裁决
            # FLAT，平仓挂单未及成交）→ 换月根 CLOSE_ONLY。
            engine.generator = _ScriptedSignal(script)  # noqa: SLF001
            return engine

        with patch(
            "futures_trading.trading.application.strategy.backtest.runner.BacktestEngine",
            side_effect=factory,
        ):
            report = run_backtest(
                _engine(bars, roll_book=_book(*events)).config,
                {SYMBOL: bars},
                {SYMBOL: get_instrument(SYMBOL)},
                run_id="b6-close-only",
            )
        assert report.config["roll_close_only_count"] == 1
        assert report.config["roll_executed_count"] == 0
        assert report.config["roll_status"] == "APPLIED"

    def test_verdict_missing_fail_closed_close_only(self) -> None:
        """裁决缺失（恢复持仓/无已收信号 bar）→ CLOSE_ONLY + P1 事件。"""
        events = [_event(DAY1, "rb2501", "rb2505", "3000", "3020")]
        bars = [*_session(DAY1, ["3020"], open_price="3020")]
        engine = _engine(bars, roll_book=_book(*events))
        _seed(engine, "1", "3000")
        result = engine.run()

        row = result.roll_events[0]
        assert row["status"] == "CLOSE_ONLY"
        assert row["reason"] == "VERDICT_MISSING"
        assert row["verdict_action"] is None
        assert row["filled_close_qty"] == "1"
        assert row["filled_open_qty"] == "0"
        # 无前一根 bar：平旧价退化为本根 open（basis=0 口径不变）
        assert row["close_price"] == str(Decimal("3020"))
        assert not any(
            str(t["order_id"]).startswith("ROLL-O-") for t in result.trades
        )
        assert engine.instance.open_positions() == []
        codes = [str(e["code"]) for e in result.risk_events]
        assert "RISK_ROLL_VERDICT_MISSING" in codes
        missing = next(
            e for e in result.risk_events if e["code"] == "RISK_ROLL_VERDICT_MISSING"
        )
        assert missing["severity"] == RiskSeverity.HIGH
        assert "ROLL_CLOSE_ONLY" in codes

    def test_verdict_stale_beyond_three_signal_bars_is_missing(self) -> None:
        """构造 4 个信号 bar 周期前的陈旧裁决 → 视同缺失走 CLOSE_ONLY。"""
        events = [_event(DAY1, "rb2501", "rb2505", "3000", "3020")]
        bars = [*_session(DAY1, ["3020"], open_price="3020")]
        engine = _engine(bars, roll_book=_book(*events))
        _seed(engine, "1", "3000")
        # 直接安装陈旧缓存：计数器已推进 4 个周期（lag=4 > 3）
        engine._verdicts._last[SYMBOL] = RollVerdict(  # noqa: SLF001
            "HOLD", Direction.LONG, DAY1, 0
        )
        engine._verdicts._seq[SYMBOL] = 4  # noqa: SLF001
        result = engine.run()

        row = result.roll_events[0]
        assert row["status"] == "CLOSE_ONLY"
        assert row["reason"] == "VERDICT_STALE"
        assert row["verdict_action"] == "HOLD"
        assert row["verdict_direction"] == "LONG"
        codes = [str(e["code"]) for e in result.risk_events]
        assert "RISK_ROLL_VERDICT_MISSING" in codes
        # 无开新腿（旧码无条件换月会在此开新 → 本用例必 FAIL）
        assert not any(
            str(t["order_id"]).startswith("ROLL-O-") for t in result.trades
        )

    def test_verdict_exit_signal_closes_only_then_reopens_next_signal(self) -> None:
        """裁决=平仓（反向信号已收）→ 只平旧，下一信号 bar 以同标签重开。"""
        events = [_event(DAY1, "rb2501", "rb2505", "3000", "3020")]
        bars = [
            *_session(DAY0, ["3000", "3001", "3002"]),
            *_session(DAY1, ["3020", "3021"], open_price="3020"),
        ]
        engine = _engine(bars, roll_book=_book(*events))
        _seed(engine, "1", "3000")
        # 换月前最后一根已收信号 bar 产出反向信号 → 裁决 FLAT；
        # 换月执行根收线后再产出同向信号 → 下一根 bar 重开。
        engine.generator = _ScriptedSignal(  # noqa: SLF001
            {
                # 事件 ts = bar 收盘时刻（bar.ts + 周期）：09:01 收线开仓；
                # 09:03（换月前最后一根已收信号 bar）反手；换月执行根收线
                # 后（09:01）再产出同向信号 → 下一根 bar 重开。
                DAY0 + timedelta(minutes=1): [Direction.LONG],
                DAY0 + timedelta(minutes=3): [Direction.SHORT],
                DAY1 + timedelta(minutes=1): [Direction.LONG],
            }
        )
        result = engine.run()

        row = result.roll_events[0]
        assert row["status"] == "CLOSE_ONLY"
        assert row["reason"] == "SIGNAL_EXIT"
        assert row["verdict_action"] == "FLAT"
        # 平旧价 = 换月前最后一根旧约 bar 收盘（价格口径不变）
        assert row["close_price"] == str(Decimal("3002"))
        assert row["filled_open_qty"] == "0"
        assert not any(
            str(t["order_id"]).startswith("ROLL-O-") for t in result.trades
        )
        codes = [str(e["code"]) for e in result.risk_events]
        assert "RISK_ROLL_VERDICT_MISSING" not in codes
        assert "ROLL_CLOSE_ONLY" in codes
        # 下一信号 bar 重开且合约正确（归一后单标签）
        assert [p.contract for p in engine.instance.open_positions()] == [LABEL]
        assert [p.direction for p in engine.instance.open_positions()] == [
            Direction.LONG
        ]
        reopen = [
            t
            for t in result.trades
            if t["offset"] == "OPEN" and t["ts"] >= DAY1 + timedelta(minutes=1)
        ]
        assert reopen and reopen[0]["contract"] == LABEL
