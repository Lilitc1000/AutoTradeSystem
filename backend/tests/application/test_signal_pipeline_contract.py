"""SignalPipeline 合约身份键回归（P1）。

CZCE（品种 ``TA`` 大写 / 合约 ``ta505`` 小写）有反向持仓时，管线的
``net_direction`` 传参键与持仓桶、``_emit_close`` 的可平手数统计、平仓单
合约都必须走同一个身份键（strip+小写）。旧实现直接用
``bar.contract or instrument.contract``：bar 无来源合约（实时/min1）时拿到
registry 形式 ``TA505``，与持仓键 ``ta505`` 恒不相等——净敞口被算成 0，
反向信号会重复开仓，平仓又「无可平持仓」静默丢单。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Money, Price, Quantity
from futures_trading.trading.application.strategy.backtest.signal_pipeline import SignalPipeline
from futures_trading.trading.domain.model.order import Order
from futures_trading.trading.domain.model.portfolio import Portfolio
from futures_trading.trading.domain.model.position import Fill, Position
from futures_trading.trading.domain.model.signal import Signal
from futures_trading.trading.domain.model.strategy import InstanceMode, StrategyInstance
from futures_trading.trading.domain.service.risk_engine import RiskEngine

TS = datetime(2024, 12, 16, 9, tzinfo=UTC)
INSTANCE = "si-pipeline-contract"


class _RecordingOrderPort:
    """记录提交指令的最小 OrderPort（不撮合，只看意图）。"""

    def __init__(self) -> None:
        self.commands: list[OrderCommand] = []

    def submit(self, command: OrderCommand) -> Order:
        self.commands.append(command)
        return Order(
            order_id=f"T-{len(self.commands)}",
            idempotency_key=f"t:{len(self.commands)}",
            instance_id=command.instance_id,
            contract=command.contract,
            symbol=command.symbol,
            direction=command.direction,
            offset=command.offset,
            quantity=command.quantity,
            price_type=command.price_type,
            limit_price=command.limit_price,
            signal_id=command.signal_id,
        )

    def cancel(self, _order_id: str) -> Order:  # pragma: no cover - 用例不撤单
        raise AssertionError("用例不撤单")

    def query(self, _order_id: str) -> Order | None:  # pragma: no cover - 用例不查单
        return None


def _bar(contract: str, close: str = "5000") -> Bar:
    value = Decimal(close)
    return Bar(
        symbol="TA",
        interval_minutes=1,
        ts=TS,
        open=value,
        high=value + Decimal("2"),
        low=value - Decimal("2"),
        close=value,
        volume=Quantity(Decimal("100")),
        contract=contract,
    )


def _setup(lots: str = "3") -> tuple[SignalPipeline, _RecordingOrderPort, Portfolio]:
    instrument = get_instrument("TA", contract="TA505")
    assert instrument.exchange.value == "CZCE"
    portfolio = Portfolio(equity=Money(Decimal("1000000")), peak_equity=Money(Decimal("1000000")))
    instance = StrategyInstance(
        instance_id=INSTANCE,
        strategy_id="demo",
        param_version=1,
        mode=InstanceMode.BACKTEST,
        capital_slice=Money(Decimal("1000000")),
        slice_peak=Money(Decimal("1000000")),
    )
    position = Position(
        instance_id=INSTANCE,
        contract="ta505",  # 持仓桶 = 内部身份键（小写）
        direction=Direction.LONG,
        multiplier=instrument.multiplier,
    )
    position.add(Fill(quantity=Quantity(Decimal(lots)), price=Price(Decimal("4900"))))
    instance.positions["ta505"] = position
    portfolio.register(instance)
    port = _RecordingOrderPort()
    pipeline = SignalPipeline(RiskEngine(), port, {"TA": instrument})
    return pipeline, port, portfolio


def _signal(direction: Direction, reason: str) -> Signal:
    return Signal(instance_id=INSTANCE, symbol="TA", direction=direction, ts=TS, reason=reason)


@pytest.mark.parametrize("bar_contract", ["", "TA505", "ta505"])
def test_czce_reverse_signal_closes_lowercase_position(bar_contract: str) -> None:
    """反向信号 → 平掉 ta505；旧代码在 ``""``/``TA505`` 时统计不到可平手数。"""
    pipeline, port, portfolio = _setup(lots="3")

    outcome = pipeline.process(
        _signal(Direction.SHORT, "reverse"),
        portfolio,
        {"TA": _bar(bar_contract)},
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        atr=Decimal("10"),
        price_type=PriceType.MARKET,
    )

    assert outcome.status == "EXECUTED", outcome.reason
    assert [command.offset for command in port.commands] == [Offset.CLOSE]
    close = port.commands[0]
    # 平仓单合约必须与持仓桶同形（身份键），否则撮合层查不到持仓桶。
    assert close.contract == "ta505"
    assert close.quantity == Quantity(Decimal("3"))
    assert close.direction is Direction.SHORT


@pytest.mark.parametrize("bar_contract", ["", "TA505", "ta505"])
def test_czce_same_direction_signal_is_ignored_not_reopened(bar_contract: str) -> None:
    """净敞口必须能读到 ta505：同向信号 IGNORED，绝不重复 OPEN。"""
    pipeline, port, portfolio = _setup(lots="3")

    outcome = pipeline.process(
        _signal(Direction.LONG, "same-direction"),
        portfolio,
        {"TA": _bar(bar_contract)},
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        atr=Decimal("10"),
        price_type=PriceType.MARKET,
    )

    assert outcome.status == "IGNORED", outcome.reason
    assert outcome.reason == "组合已持有同向净敞口"
    assert port.commands == []


def test_fixed_lots_override_atr_sizing() -> None:
    """策略显式 lots=正整数 → 回测按固定手数下单（与实盘 FIXED 对齐）。"""
    pipeline, port, portfolio = _setup(lots="3")
    instance = portfolio.instances[INSTANCE]
    instance.positions.clear()  # 空仓，允许开多
    signal = Signal(
        instance_id=INSTANCE,
        symbol="TA",
        direction=Direction.LONG,
        ts=TS,
        reason="fixed-lots",
        lots=7,
        stop_loss=Decimal("4900"),
    )
    outcome = pipeline.process(
        signal,
        portfolio,
        {"TA": _bar("ta505")},
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        atr=Decimal("10"),
        price_type=PriceType.MARKET,
    )
    assert outcome.status == "EXECUTED", outcome.reason
    assert outcome.lots == 7
    assert outcome.binding_layer == "FIXED"
    assert len(port.commands) == 1
    assert port.commands[0].offset is Offset.OPEN
    assert port.commands[0].quantity == Quantity(Decimal("7"))


def _setup_rb(*, total: str = "3", today: str = "1") -> tuple[SignalPipeline, _RecordingOrderPort, Portfolio]:
    instrument = get_instrument("rb")
    assert instrument.exchange.value == "SHFE"
    portfolio = Portfolio(equity=Money(Decimal("1000000")), peak_equity=Money(Decimal("1000000")))
    instance = StrategyInstance(
        instance_id=INSTANCE,
        strategy_id="demo",
        param_version=1,
        mode=InstanceMode.BACKTEST,
        capital_slice=Money(Decimal("1000000")),
        slice_peak=Money(Decimal("1000000")),
    )
    position = Position(
        instance_id=INSTANCE,
        contract="rb2510",
        direction=Direction.LONG,
        multiplier=instrument.multiplier,
    )
    position.add(Fill(quantity=Quantity(Decimal(total)), price=Price(Decimal("3450"))))
    position.today_quantity = Quantity(Decimal(today))
    instance.positions["rb2510"] = position
    portfolio.register(instance)
    port = _RecordingOrderPort()
    pipeline = SignalPipeline(RiskEngine(), port, {"rb": instrument})
    return pipeline, port, portfolio


def _rb_bar() -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=1,
        ts=TS,
        open=Price(Decimal("3500")),
        high=Price(Decimal("3510")),
        low=Price(Decimal("3490")),
        close=Price(Decimal("3500")),
        volume=Quantity(Decimal("100")),
        contract="rb2510",
    )


@pytest.mark.parametrize(
    ("lots", "expected"),
    [
        (2, [(Offset.CLOSE_YESTERDAY, Decimal("2"))]),
        (3, [(Offset.CLOSE_YESTERDAY, Decimal("2")), (Offset.CLOSE_TODAY, Decimal("1"))]),
    ],
)
def test_partial_close_mixed_today_yesterday_closes_yesterday_first(
    lots: int, expected: list[tuple[Offset, Decimal]]
) -> None:
    """B-01：混合今昨的部分平仓一律先平昨再平今（与实盘一致）。"""
    pipeline, port, portfolio = _setup_rb(total="3", today="1")
    signal = Signal(
        instance_id=INSTANCE,
        symbol="rb",
        direction=Direction.SHORT,
        ts=TS,
        reason="partial",
        close_lots=lots,
    )
    outcome = pipeline.process(
        signal,
        portfolio,
        {"rb": _rb_bar()},
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        atr=Decimal("10"),
        price_type=PriceType.MARKET,
    )
    assert outcome.status == "EXECUTED", outcome.reason
    assert [(command.offset, command.quantity) for command in port.commands] == [
        (offset, Quantity(quantity)) for offset, quantity in expected
    ]


def test_full_close_mixed_today_yesterday_closes_yesterday_first() -> None:
    """全平与部分平仓一致：SHFE 混合今昨先平昨再平今（不再保留回测旧口径）。"""
    pipeline, port, portfolio = _setup_rb(total="3", today="1")
    signal = Signal(
        instance_id=INSTANCE,
        symbol="rb",
        direction=Direction.SHORT,
        ts=TS,
        reason="exit-all",
    )
    outcome = pipeline.process(
        signal,
        portfolio,
        {"rb": _rb_bar()},
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        atr=Decimal("10"),
        price_type=PriceType.MARKET,
    )
    assert outcome.status == "EXECUTED", outcome.reason
    assert [(command.offset, command.quantity) for command in port.commands] == [
        (Offset.CLOSE_YESTERDAY, Quantity(Decimal("2"))),
        (Offset.CLOSE_TODAY, Quantity(Decimal("1"))),
    ]
