"""经典回测成本接入（Wave RC-A2）：计费/滑点/保证金/报告块。

覆盖 W-RC-C04/C05/C08 的回测部分：按手/按额、平今平昨、默认滑点 0、
保证金不足拒绝并计数、缺 profile fail-closed、cost 报告字段。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Money, Price, Quantity
from futures_trading.trading.application.strategy.backtest.engine import (
    BacktestConfig,
    BacktestEngine,
)
from futures_trading.trading.domain.errors import (
    CostProfileIncompleteError,
    CostProfileNotFoundError,
    InsufficientPositionError,
)
from futures_trading.trading.domain.model.instrument import Exchange, Instrument
from futures_trading.trading.domain.model.order import Offset, Order, OrderStatus, PriceType
from futures_trading.trading.domain.model.signal import Direction
from futures_trading.trading.domain.model.strategy import StrategyType
from futures_trading.trading.domain.service.cost_model import (
    CommissionMode,
    CostModel,
    CostProfile,
    SlippageConfig,
    SlippageMode,
)
from futures_trading.trading.infrastructure.backtest.backtest_broker import BacktestBroker
from futures_trading.trading.infrastructure.backtest.market_data import BacktestMarketData
from tests.support.cost import (
    TEST_EFFECTIVE_FROM,
    bucket_cost_model,
    default_cost_model,
)

TS = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


@pytest.fixture
def instrument() -> Instrument:
    return Instrument(
        symbol="rb",
        contract="rb2510",
        name="螺纹钢",
        exchange=Exchange.SHFE,
        multiplier=Decimal("10"),
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.12"),
    )


def _bar(
    open_price: str = "3500", *, contract: str = "rb2510", ts: datetime | None = None
) -> Bar:
    value = Decimal(open_price)
    return Bar(
        symbol="rb",
        interval_minutes=1,
        ts=ts or TS,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Quantity(Decimal("1000")),
        contract=contract,
    )


def _command(
    *,
    direction: Direction = Direction.LONG,
    offset: Offset = Offset.OPEN,
    qty: str = "1",
) -> OrderCommand:
    return OrderCommand(
        instance_id="bt-cost",
        contract="rb2510",
        symbol="rb",
        direction=direction,
        offset=offset,
        quantity=Quantity(Decimal(qty)),
        price_type=PriceType.MARKET,
        signal_id="sig-cost",
    )


def _notional_model() -> CostModel:
    """按额品种：开/平昨 0.0001、平今 0.0002，券商每手 0.01。"""
    profile = CostProfile(
        symbol="rb",
        effective_from=TEST_EFFECTIVE_FROM,
        exchange="SHFE",
        commission_mode=CommissionMode.BY_NOTIONAL,
        open_rate=Decimal("0.0001"),
        close_rate=Decimal("0.0001"),
        close_today_rate=Decimal("0.0002"),
        close_yesterday_rate=Decimal("0.0001"),
        broker_per_lot_fee=Decimal("0.01"),
        margin_exchange_rate=Decimal("0.12"),
    )
    return CostModel([profile])


def _broker(
    instrument: Instrument,
    *,
    cost_model: CostModel | None = None,
    capital: str = "100000",
) -> BacktestBroker:
    return BacktestBroker(
        initial_capital=Money(Decimal(capital)),
        cost_model=cost_model or default_cost_model(),
        instruments={instrument.contract: instrument},
    )


class TestCommission:
    def test_per_lot_plus_broker_fee_and_zero_slippage(self, instrument: Instrument) -> None:
        broker = _broker(instrument)
        broker.submit(_command(qty="2"))
        filled = broker.on_bar(_bar())
        assert filled[0].avg_fill_price == Price(Decimal("3500"))  # 默认滑点 0
        # 2 手 × 10 + 0.01 × 2 = 20.02
        assert broker.commission_total == Decimal("20.02")
        assert broker.balance == Money(Decimal("100000") - Decimal("20.02"))
        assert broker.trade_log[-1]["slippage_cost"] == Decimal("0")
        assert broker.slippage_total == Decimal("0")

    def test_by_notional_open_and_close_today_rates(self, instrument: Instrument) -> None:
        broker = _broker(instrument, cost_model=_notional_model())
        broker.submit(_command(qty="1"))
        broker.on_bar(_bar())
        # 3500 × 10 × 1 × 0.0001 + 0.01 = 3.51
        assert broker.commission_total == Decimal("3.51")
        broker.submit(_command(direction=Direction.SHORT, offset=Offset.CLOSE_TODAY))
        broker.on_bar(_bar("3510"))
        # 平今：3510 × 10 × 0.0002 + 0.01 = 7.03
        assert broker.commission_total == Decimal("3.51") + Decimal("7.03")
        assert broker.trade_log[-1]["close_bucket"] == "TODAY"

    def test_roll_positions_to_new_day_moves_today_to_yesterday(
        self, instrument: Instrument
    ) -> None:
        broker = _broker(instrument, cost_model=_notional_model())
        broker.submit(_command(qty="1"))
        broker.on_bar(_bar())
        # 走生产日切入口（引擎在 trading_day_of 变化时调用），不手工改 Position。
        broker.roll_positions_to_new_day()
        broker.submit(_command(direction=Direction.SHORT, offset=Offset.CLOSE_YESTERDAY))
        broker.on_bar(_bar("3510"))
        # 平昨：3510 × 10 × 0.0001 + 0.01 = 3.52
        assert broker.commission_total == Decimal("3.51") + Decimal("3.52")
        assert broker.trade_log[-1]["close_bucket"] == "YESTERDAY"

    def test_missing_profile_fails_closed(self, instrument: Instrument) -> None:
        other = CostModel(
            [
                CostProfile(
                    symbol="i",
                    effective_from=TEST_EFFECTIVE_FROM,
                    exchange="DCE",
                    commission_mode=CommissionMode.PER_LOT,
                    open_per_lot=Decimal("1"),
                    close_today_per_lot=Decimal("1"),
                    close_yesterday_per_lot=Decimal("1"),
                    margin_exchange_rate=Decimal("0.13"),
                )
            ]
        )
        broker = _broker(instrument, cost_model=other)
        broker.submit(_command())
        with pytest.raises(CostProfileNotFoundError):
            broker.on_bar(_bar())

    def test_close_yesterday_exceeds_yesterday_bucket_fails_closed(
        self, instrument: Instrument
    ) -> None:
        broker = _broker(instrument, cost_model=_notional_model())
        broker.submit(_command())
        broker.on_bar(_bar())
        # 今仓只有 1 手；显式平昨 1 手必须 fail-closed，不默认平今/平昨。
        broker.submit(_command(direction=Direction.SHORT, offset=Offset.CLOSE_YESTERDAY))
        with pytest.raises(InsufficientPositionError):
            broker.on_bar(_bar("3510"))

    def test_missing_close_today_bucket_fails_closed_in_backtest(
        self, instrument: Instrument
    ) -> None:
        profile = CostProfile(
            symbol="rb",
            effective_from=TEST_EFFECTIVE_FROM,
            exchange="SHFE",
            commission_mode=CommissionMode.PER_LOT,
            open_per_lot=Decimal("10"),
            close_yesterday_per_lot=Decimal("10"),
            # close_today 未配置：平今必须 fail-closed，不得拿通用 close 兜底。
            margin_exchange_rate=Decimal("0.12"),
        )
        broker = _broker(instrument, cost_model=CostModel([profile]))
        broker.submit(_command())
        broker.on_bar(_bar())
        broker.submit(_command(direction=Direction.SHORT, offset=Offset.CLOSE_TODAY))
        with pytest.raises(CostProfileIncompleteError):
            broker.on_bar(_bar("3510"))

    def test_night_session_trade_date_uses_next_trading_day(
        self, instrument: Instrument
    ) -> None:
        # 周五 21:00 夜盘归下周一（2026-11-16），版本解析必须按交易日而非自然日。
        old = CostProfile(
            symbol="rb",
            effective_from=date(2026, 11, 13),
            exchange="SHFE",
            commission_mode=CommissionMode.PER_LOT,
            open_per_lot=Decimal("10"),
            close_today_per_lot=Decimal("10"),
            close_yesterday_per_lot=Decimal("10"),
            broker_per_lot_fee=Decimal("0"),
            margin_exchange_rate=Decimal("0.12"),
        )
        new = CostProfile(
            symbol="rb",
            effective_from=date(2026, 11, 16),
            exchange="SHFE",
            commission_mode=CommissionMode.PER_LOT,
            open_per_lot=Decimal("20"),
            close_today_per_lot=Decimal("20"),
            close_yesterday_per_lot=Decimal("20"),
            broker_per_lot_fee=Decimal("0"),
            margin_exchange_rate=Decimal("0.12"),
        )
        broker = _broker(instrument, cost_model=CostModel([old, new]))
        broker.submit(_command())
        broker.on_bar(_bar(ts=datetime(2026, 11, 13, 21, 0)))
        # 正确：21:00 属 2026-11-16 → 20 元/手；错误用 date() 会选 11-13 的 10 元。
        assert broker.commission_total == Decimal("20")


class TestEngineTradingDayRoll:
    """引擎生产路径日切：周五 21:00 夜盘触发今仓转昨仓，平仓按平昨计费。"""

    def test_friday_night_engine_roll_uses_yesterday_rate(
        self, instrument: Instrument
    ) -> None:
        cost_model = bucket_cost_model()
        bars = [
            _bar("3500", ts=datetime(2026, 11, 13, 14, 59)),
            _bar("3500", ts=datetime(2026, 11, 13, 21, 0)),
            _bar("3600", ts=datetime(2026, 11, 13, 21, 1)),
        ]
        broker = BacktestBroker(
            initial_capital=Money(Decimal("1000000")),
            cost_model=cost_model,
            instruments={instrument.contract: instrument},
        )
        engine = BacktestEngine(
            BacktestConfig(
                strategy_type=StrategyType.TREND_ATR,
                universe=("rb",),
                params={},
                cost_model=cost_model,
            ),
            BacktestMarketData({"rb": bars}),
            broker,
            {"rb": instrument},
        )
        seed = Order(
            order_id="seed-open",
            idempotency_key="seed-open",
            instance_id="bt-cost",
            contract="rb2510",
            symbol="rb",
            direction=Direction.LONG,
            offset=Offset.OPEN,
            quantity=Quantity(Decimal("1")),
            price_type=PriceType.MARKET,
        )
        broker.force_fill(seed, seed.quantity, Price(Decimal("3500")), bars[0].ts)
        engine._fills.apply_fills([seed])  # noqa: SLF001 - 同步引擎实例持仓
        # 周五日盘提交平今；21:00 夜盘日切后才被撮合，必须按平昨计费。
        close = broker.submit(
            OrderCommand(
                instance_id="bt-cost",
                contract="rb2510",
                symbol="rb",
                direction=Direction.SHORT,
                offset=Offset.CLOSE_TODAY,
                quantity=Quantity(Decimal("1")),
                price_type=PriceType.LIMIT,
                limit_price=Price(Decimal("3601")),
                signal_id="engine-day-roll",
            )
        )
        engine.run()
        assert broker.trade_log[-1]["order_id"] == close.order_id
        assert broker.trade_log[-1]["close_bucket"] == "YESTERDAY"
        # 开 10.01 + 平昨 10.01；若日切未生效会取平今 20.01 → 30.02。
        assert broker.commission_total == Decimal("20.02")
        assert broker.positions[("bt-cost", "rb2510")].quantity == Decimal("0")


class TestSlippage:
    def test_ticks_slippage_is_adverse_and_reported(self, instrument: Instrument) -> None:
        model = CostModel(
            [default_cost_model().profiles[0]],
            slippage=SlippageConfig(mode=SlippageMode.TICKS, value=Decimal("2")),
        )
        broker = _broker(instrument, cost_model=model)
        broker.submit(_command(direction=Direction.LONG))
        broker.on_bar(_bar("3500"))
        assert broker.trade_log[-1]["price"] == Price(Decimal("3502"))
        # 2 tick × 10 乘数 × 1 手 = 20
        assert broker.slippage_total == Decimal("20")

    def test_limit_fill_has_no_slippage(self, instrument: Instrument) -> None:
        model = CostModel(
            [default_cost_model().profiles[0]],
            slippage=SlippageConfig(mode=SlippageMode.TICKS, value=Decimal("2")),
        )
        broker = _broker(instrument, cost_model=model)
        broker.submit(
            OrderCommand(
                instance_id="bt-cost",
                contract="rb2510",
                symbol="rb",
                direction=Direction.LONG,
                offset=Offset.OPEN,
                quantity=Quantity(Decimal("1")),
                price_type=PriceType.LIMIT,
                limit_price=Price(Decimal("3496")),
                signal_id="limit",
            )
        )
        broker.on_bar(_bar("3500"))
        assert broker.trade_log[-1]["price"] == Price(Decimal("3496"))
        assert broker.slippage_total == Decimal("0")


class TestMargin:
    def test_sufficient_margin_passes_at_exact_boundary(self, instrument: Instrument) -> None:
        # 保证金 3500×10×0.12 = 4200；手续费 10.01；可用恰好等于两者之和。
        broker = _broker(instrument, capital="4210.01")
        broker.submit(_command())
        broker.on_bar(_bar())
        assert broker.margin_insufficient_rejects == 0
        assert broker.positions[("bt-cost", "rb2510")].quantity == Decimal("1")
        assert broker.margin_peak == Decimal("4200")

    def test_insufficient_margin_rejects_without_scaling(self, instrument: Instrument) -> None:
        broker = _broker(instrument, capital="4210.00")
        order = broker.submit(_command())
        filled = broker.on_bar(_bar())
        assert filled == []
        assert order.status is OrderStatus.REJECTED
        assert broker.margin_insufficient_rejects == 1
        assert ("bt-cost", "rb2510") not in broker.positions
        assert broker.balance == Money(Decimal("4210.00"))

    def test_margin_peak_revalues_while_holding(self, instrument: Instrument) -> None:
        broker = _broker(instrument)
        broker.submit(_command())
        broker.on_bar(_bar("3500"))
        assert broker.margin_peak == Decimal("4200")
        # 持仓期间价格抬升到 4000：峰值按最新价重估为 4800（无新成交）。
        broker.on_bar(_bar("4000", ts=datetime(2026, 1, 5, 9, 1, tzinfo=UTC)))
        assert broker.margin_peak == Decimal("4800")


class TestCostSummary:
    def test_summary_carries_versions_totals_and_comparability(
        self, instrument: Instrument
    ) -> None:
        broker = _broker(instrument)
        broker.submit(_command())
        broker.on_bar(_bar())
        summary = broker.cost_summary(roll_cost=Decimal("0"))
        assert summary["slippage_total"] == "0"
        assert Decimal(summary["margin_peak"]) == Decimal("4200")
        assert Decimal(summary["commission_total"]) == Decimal("10.01")
        assert summary["margin_insufficient_rejects"] == 0
        assert summary["comparable"] is False  # EXCHANGE_DEFAULT 未校准
        versions = summary["profile_versions"]
        assert isinstance(versions, list) and versions[0]["symbol"] == "rb"
        assert versions[0]["source"] == "EXCHANGE_DEFAULT"

    def test_broker_requires_explicit_cost_model(self, instrument: Instrument) -> None:
        with pytest.raises(ValidationError, match="CostModel"):
            BacktestBroker(
                initial_capital=Money(Decimal("100000")),
                instruments={instrument.contract: instrument},
            )


@pytest.mark.db
async def test_build_job_cost_model_missing_profile_fails_closed(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """生产入口：DB 无该品种 profile → CostProfileError（worker 转任务 FAILED）。"""
    from futures_trading.trading.application.settlement import CostProfileError
    from futures_trading.trading.application.settlement import cost_profile as cost_profile_service
    from futures_trading.trading.application.strategy.backtest import backtest_service as backtest_service

    monkeypatch.setattr(cost_profile_service, "database", db)
    with pytest.raises(CostProfileError) as excinfo:
        await backtest_service.build_job_cost_model({"symbols": ["zz"], "interval": "day"})
    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "COST_PROFILE_NOT_FOUND"
