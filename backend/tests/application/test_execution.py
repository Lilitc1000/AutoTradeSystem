"""执行器单测：追单循环（方案②）。

覆盖用户核心场景：要 10 手但盘口只有 2 手 → 部分成交 → 撤单 → 更激进价格重发。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.execution import ExecutionConfig, ExecutionService
from futures_trading.trading.application.execution import executor as execution_module
from futures_trading.trading.domain.model.instrument import ContractStatus, Exchange, Instrument
from futures_trading.trading.domain.model.order import Offset, Order, PriceType
from futures_trading.trading.domain.model.signal import Direction

NOW = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)


def _instrument(symbol: str = "rb") -> Instrument:
    return Instrument(
        symbol=symbol,
        contract=f"{symbol}2701",
        name="螺纹钢",
        exchange=Exchange.SHFE,
        multiplier=Decimal("10"),
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.1"),
        status=ContractStatus.ACTIVE,
    )


def _tick(ask: str = "3084", bid: str = "3082", last: str = "3083") -> Tick:
    return Tick(
        symbol="rb",
        ts=NOW,
        last_price=Price(Decimal(last)),
        bid_price=Price(Decimal(bid)),
        ask_price=Price(Decimal(ask)),
    )


def _command(quantity: str = "10", price_type: PriceType = PriceType.LIMIT) -> OrderCommand:
    return OrderCommand(
        instance_id="i1",
        contract="rb2701",
        symbol="rb",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Quantity(Decimal(quantity)),
        price_type=price_type,
        limit_price=Price(Decimal("3084")),
        signal_id="s1",
    )


class FakeOrderPort:
    """按 fill_plan 模拟每轮成交数量（None=全成交）。

    撤单模拟真实 CTP 的异步确认：``cancel`` 只登记请求，请求后的下一次
    ``query`` 仍为非终态（执行器据此写撤单来源标记），再下一次才进入终态。
    """

    def __init__(
        self, fill_plan: list[str] | None = None, *, cancel_settle_queries: int = 2
    ) -> None:
        self.fill_plan = fill_plan
        self.submitted: list[OrderCommand] = []
        self.cancelled: list[str] = []
        self.orders: dict[str, Order] = {}
        self._seq = 0
        self._cancel_settle_queries = cancel_settle_queries
        self._pending_cancel: dict[str, int] = {}

    def submit(self, command: OrderCommand) -> Order:
        self._seq += 1
        order_id = f"o{self._seq}"
        order = Order(
            order_id=order_id,
            idempotency_key=command.idempotency_key,
            instance_id=command.instance_id,
            contract=command.contract,
            symbol=command.symbol,
            direction=command.direction,
            offset=command.offset,
            quantity=command.quantity,
            price_type=command.price_type,
            limit_price=Decimal(command.limit_price or 0),
            signal_id=command.signal_id,
        )
        order.submit()
        round_index = len(self.submitted)
        planned = (
            Decimal(self.fill_plan[min(round_index, len(self.fill_plan) - 1)])
            if self.fill_plan
            else Decimal(command.quantity)
        )
        filled = min(planned, Decimal(command.quantity))
        if filled > 0:
            order.partial_fill(filled, Decimal(command.limit_price or 0))
        self.orders[order_id] = order
        self.submitted.append(command)
        return order

    def cancel(self, order_id: str) -> Order:
        order = self.orders[order_id]
        if not order.is_final:
            self._pending_cancel[order_id] = 0
        self.cancelled.append(order_id)
        return order

    def query(self, order_id: str) -> Order | None:
        order = self.orders.get(order_id)
        if order is None:
            return None
        pending = self._pending_cancel.get(order_id)
        if pending is not None and not order.is_final:
            pending += 1
            if pending >= self._cancel_settle_queries:
                order.cancel()
                self._pending_cancel.pop(order_id, None)
            else:
                self._pending_cancel[order_id] = pending
        return order


def _service(port: FakeOrderPort, config: ExecutionConfig | None = None) -> ExecutionService:
    return ExecutionService(
        order_port=port,
        tick_provider=lambda _contract, _account_id=None: _tick(),
        instruments={"rb": _instrument()},
        config=config,
    )


class TestExecute:
    @pytest.mark.asyncio
    async def test_full_fill(self) -> None:
        port = FakeOrderPort(fill_plan=["10"])
        result = await _service(port).execute(_command())
        assert result.filled == Quantity(Decimal("10"))
        assert result.completed is True
        assert result.attempts == 1
        assert not port.cancelled  # 一次成交完，无需撤单

    @pytest.mark.asyncio
    async def test_chase_cancel_marks_executor_cancel_source(self) -> None:
        """INV-F10-24：执行器自身追价撤单必须落可辨识标记（order_id）。"""
        port = FakeOrderPort(fill_plan=["2", "8"])
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        marked: list[str] = []

        async def _mark(order_id: str) -> None:
            marked.append(order_id)

        service = ExecutionService(
            order_port=port,
            tick_provider=lambda _contract, _account_id=None: _tick(),
            instruments={"rb": _instrument()},
            config=config,
            cancel_marker=_mark,
        )
        result = await service.execute(_command(price_type=PriceType.MARKET))
        assert result.completed is True
        # 只标记执行器真正撤掉的订单，且与 OrderPort.cancel 的对象一致。
        assert marked == port.cancelled
        assert len(marked) == 1

    @pytest.mark.asyncio
    async def test_partial_then_chase(self) -> None:
        """用户场景：10 手但盘口只吃下 2 手 → 撤单后追价补 8 手。"""
        port = FakeOrderPort(fill_plan=["2", "8"])
        # FakeOrderPort 在 submit 时已给出本轮成交，毫秒级等待即可走完轮询分支。
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        result = await _service(port, config).execute(_command(price_type=PriceType.MARKET))
        assert result.filled == Quantity(Decimal("10"))
        assert result.completed is True
        assert result.attempts == 2
        assert len(port.cancelled) == 1  # 第一轮未成交部分被撤
        # 追价：第二轮限价必须比第一轮更激进（买入向上）
        first_price = Decimal(port.submitted[0].limit_price or 0)
        second_price = Decimal(port.submitted[1].limit_price or 0)
        assert second_price > first_price
        # 首轮 = 卖一(3084) + 2 tick = 3086
        assert first_price == Decimal("3086")

    @pytest.mark.asyncio
    async def test_chase_first_round_reuses_command_key_then_changes(self) -> None:
        """F-82：首轮沿用原幂等键（与出口占位同一 order_id），后续轮换 key。"""
        port = FakeOrderPort(fill_plan=["2", "8"])
        command = _command(price_type=PriceType.MARKET)
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        service = _service(port, config)

        await service.execute(command)

        assert len(port.submitted) == 2
        assert port.submitted[0].idempotency_key == command.idempotency_key
        assert port.submitted[0].round_id is None
        assert port.submitted[1].idempotency_key != command.idempotency_key
        assert port.submitted[1].round_id is not None
        # 首轮已真正提交：出口失败路径据此避免把占位行误置 REJECTED。
        assert service.has_submitted(command.idempotency_key)
        assert not service.has_submitted(command.idempotency_key + "-never")

    def test_sync_chase_first_round_reuses_command_key_then_changes(self) -> None:
        """同步追价路径与异步保持一致（出口占位行可被首笔投影合并）。"""
        port = FakeOrderPort(fill_plan=["2", "8"])
        command = _command(price_type=PriceType.MARKET)
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        service = _service(port, config)

        service.submit(command)

        assert len(port.submitted) == 2
        assert port.submitted[0].idempotency_key == command.idempotency_key
        assert port.submitted[0].round_id is None
        assert port.submitted[1].idempotency_key != command.idempotency_key
        assert service.has_submitted(command.idempotency_key)


    @pytest.mark.asyncio
    async def test_give_up_after_max_attempts(self) -> None:
        port = FakeOrderPort(fill_plan=["1", "1", "1", "1"])
        config = ExecutionConfig(max_attempts=3, timeout_seconds=0.1, poll_interval=0.001)
        result = await _service(port, config).execute(_command("10", price_type=PriceType.MARKET))
        assert result.attempts == 3
        assert result.filled == Quantity(Decimal("3"))
        assert result.remaining == Quantity(Decimal("7"))
        assert result.completed is False
        assert len(port.cancelled) == 3

    @pytest.mark.asyncio
    async def test_slippage_guard_stops_chasing(self) -> None:
        """滑点保护：上限设死，第二轮价格超限则立即停止（宁可少开不多亏）。"""
        port = FakeOrderPort(fill_plan=["1"])
        config = ExecutionConfig(
            tick_offset=2,
            chase_step_ticks=10,
            max_slippage_ticks=3,
            timeout_seconds=0.1,
            poll_interval=0.001,
        )
        result = await _service(port, config).execute(_command("10", price_type=PriceType.MARKET))
        # 第二轮偏移 12 tick > 上限 3 tick → 不再追
        assert result.attempts == 1
        assert result.completed is False

    @pytest.mark.asyncio
    async def test_no_tick_falls_back_to_single_submit(self) -> None:
        """无行情：无法定价，原样提交一次。"""
        port = FakeOrderPort()
        service = ExecutionService(
            order_port=port,
            tick_provider=lambda _contract, _account_id=None: None,
            instruments={"rb": _instrument()},
        )
        result = await service.execute(_command("5"))
        assert result.filled == Quantity(Decimal("5"))
        assert result.attempts == 1

    @pytest.mark.asyncio
    async def test_sell_chases_downward(self) -> None:
        port = FakeOrderPort(fill_plan=["2", "8"])
        command = OrderCommand(
            instance_id="i1",
            contract="rb2701",
            symbol="rb",
            direction=Direction.SHORT,
            offset=Offset.CLOSE,
            quantity=Quantity(Decimal("10")),
            price_type=PriceType.MARKET,
            limit_price=Price(Decimal("3082")),
            signal_id="s2",
        )
        result = await _service(
            port, ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        ).execute(command)
        assert result.completed is True
        first = Decimal(port.submitted[0].limit_price or 0)
        second = Decimal(port.submitted[1].limit_price or 0)
        # 卖出向下追（更容易成交）
        assert second < first
        assert first == Decimal("3080")  # 买一(3082) - 2 tick


    @pytest.mark.asyncio
    async def test_market_command_chases_with_limit_orders(self) -> None:
        """MARKET 语义必须落到限价单（SimNow/上期所不支持市价单）。"""
        port = FakeOrderPort(fill_plan=["10"])
        result = await _service(port).execute(_command(price_type=PriceType.MARKET))
        assert result.completed is True
        assert port.submitted[0].price_type is PriceType.LIMIT
        assert Decimal(port.submitted[0].limit_price or 0) == Decimal("3086")


class TestLimitNotChased:
    """P0-2：用户显式限价单必须原价提交，不得被对手价追价覆盖。"""

    @pytest.mark.asyncio
    async def test_user_limit_price_is_submitted_unchanged(self) -> None:
        port = FakeOrderPort(fill_plan=["0"])
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        command = replace(_command("1"), limit_price=Price(Decimal("2900")))
        result = await _service(port, config).execute(command)
        assert len(port.submitted) == 1
        assert Decimal(port.submitted[0].limit_price or 0) == Decimal("2900")
        assert port.submitted[0].price_type is PriceType.LIMIT
        assert port.cancelled == []  # 挂单保留，不撤单
        assert result.attempts == 1
        assert result.completed is False
        assert result.remaining == Quantity(Decimal("1"))

    def test_sync_user_limit_price_is_submitted_unchanged(self) -> None:
        port = FakeOrderPort(fill_plan=["0"])
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        command = replace(_command("1"), limit_price=Price(Decimal("2900")))
        service = ExecutionService(
            port, lambda _c, _a=None: _tick(), {"rb": _instrument()}, config
        )
        order = service.submit(command)
        assert len(port.submitted) == 1
        assert Decimal(port.submitted[0].limit_price or 0) == Decimal("2900")
        assert port.cancelled == []
        assert order is port.orders[order.order_id]

    @pytest.mark.asyncio
    async def test_limit_far_price_not_rewritten_even_with_tick(self) -> None:
        """限价 2900、对手价 3084：结果价必须是 2900（W1-05 现场）。"""
        port = FakeOrderPort(fill_plan=["0"])
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        command = _command("1")
        command = replace(command, limit_price=Price(Decimal("2900")))
        await _service(port, config).execute(command, tick=_tick(ask="3084"))
        assert [str(item.limit_price) for item in port.submitted] == ["2900"]


class TestConfig:
    def test_invalid_config_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_attempts"):
            ExecutionConfig(max_attempts=0)
        with pytest.raises(ValueError, match="tick 偏移"):
            ExecutionConfig(tick_offset=-1)


class TestSyncSubmitAsOrderPort:
    """同步入口（OrderPort 鸭子类型）：策略管线无感接入（日盘 10-20 补）。"""

    def test_submit_chases_and_returns_order(self) -> None:
        port = FakeOrderPort(fill_plan=["2", "8"])
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        service = ExecutionService(port, lambda _c, _a=None: _tick(), {"rb": _instrument()}, config)
        order = service.submit(_command("10", price_type=PriceType.MARKET))
        # 追单是多笔订单：submit 返回最后一轮（OrderPort 语义），
        # 总成交 = 各轮累计（2 + 8）
        assert order.is_final
        total = sum((Decimal(o.filled_quantity) for o in port.orders.values()), Decimal("0"))
        assert total == Decimal("10")
        assert len(port.cancelled) == 1  # 第一轮部分成交后撤单

    def test_sync_market_chases_with_limit_orders(self) -> None:
        """W2-06：同步路径的 MARKET 也必须落成 LIMIT 追价（不能真发市价单）。"""
        port = FakeOrderPort(fill_plan=["10"])
        service = ExecutionService(port, lambda _c, _a=None: _tick(), {"rb": _instrument()})
        service.submit(_command(price_type=PriceType.MARKET))
        assert port.submitted[0].price_type is PriceType.LIMIT
        assert Decimal(port.submitted[0].limit_price or 0) == Decimal("3086")

    def test_submit_delegates_cancel_and_query(self) -> None:
        port = FakeOrderPort(fill_plan=["2"])  # 只成 2 手，非终态
        config = ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001)
        service = ExecutionService(port, lambda _c, _a=None: _tick(), {"rb": _instrument()}, config)
        order = service.submit(_command("5", price_type=PriceType.MARKET))
        assert service.query(order.order_id) is order
        service.cancel(order.order_id)  # 委托给内部 port
        assert port.cancelled


# ---- 新 P1-1：撤单确认与迟到成交 ----


import time  # noqa: E402


class DelayedCancelPort(FakeOrderPort):
    """撤单异步：撤单后延迟一段时间才回报终态，并带一笔迟到成交。"""

    def __init__(
        self,
        fill_plan: list[str] | None = None,
        *,
        late_fill: str = "3",
        delay: float = 0.05,
    ) -> None:
        super().__init__(fill_plan)
        self.late_fill = Decimal(late_fill)
        self.delay = delay
        self._cancel_deadline: dict[str, float] = {}

    def cancel(self, order_id: str) -> Order:
        self.cancelled.append(order_id)
        self._cancel_deadline[order_id] = time.monotonic() + self.delay
        return self.orders[order_id]

    def query(self, order_id: str) -> Order | None:
        order = self.orders.get(order_id)
        if order is None:
            return None
        deadline = self._cancel_deadline.get(order_id)
        if deadline is not None and time.monotonic() >= deadline:
            self._cancel_deadline.pop(order_id, None)
            if not order.is_final:
                remaining = Decimal(order.quantity) - Decimal(order.filled_quantity)
                qty = min(self.late_fill, remaining)
                if qty > 0:
                    order.partial_fill(qty, Decimal(str(order.limit_price or 0)))
            if not order.is_final:
                order.cancel()
        return order


class NeverFinalCancelPort(FakeOrderPort):
    """撤单永远没有终态回报（柜台确认丢失），每轮只成交 2 手。"""

    def cancel(self, order_id: str) -> Order:
        self.cancelled.append(order_id)
        return self.orders[order_id]

    def submit(self, command: OrderCommand) -> Order:
        order = super().submit(command)
        order.partial_fill(min(Decimal("2"), Decimal(command.quantity)), Decimal(command.limit_price or 0))
        return order


class ExternalCancelBeforeChasePort(FakeOrderPort):
    """第一轮等待成交期间用户撤单已到账：执行器必须停止追价。"""

    def query(self, order_id: str) -> Order | None:
        order = self.orders.get(order_id)
        if order is not None and not order.is_final:
            order.cancel()
        return order


class LateExternalCancelPort(FakeOrderPort):
    """投影滞后：执行器发出撤单请求时外部撤单才在本地投影生效。"""

    def cancel(self, order_id: str) -> Order:
        order = self.orders[order_id]
        self.cancelled.append(order_id)
        # 柜台已无此单（外部先撤），撤单请求只是空转；投影在本次请求时追平。
        if not order.is_final:
            order.cancel()
        return order


class TestCancelConfirmation:
    @pytest.mark.asyncio
    async def test_external_cancel_stops_chasing(self) -> None:
        """外部撤单已到账：不再调用撤单、不写标记、不重报下一轮。"""
        port = ExternalCancelBeforeChasePort(fill_plan=["2", "8"])
        marked: list[str] = []

        async def _mark(order_id: str) -> None:
            marked.append(order_id)

        service = ExecutionService(
            order_port=port,
            tick_provider=lambda _contract, _account_id=None: _tick(),
            instruments={"rb": _instrument()},
            config=ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001),
            cancel_marker=_mark,
        )
        result = await service.execute(_command(price_type=PriceType.MARKET))
        assert len(port.submitted) == 1
        assert port.cancelled == []
        assert marked == []
        assert result.filled == Quantity(Decimal("2"))
        assert result.completed is False

    @pytest.mark.asyncio
    async def test_external_cancel_does_not_write_executor_marker(self) -> None:
        """投影滞后下外部撤单先生效：即使发出撤单请求也不得误标来源。"""
        port = LateExternalCancelPort(fill_plan=["2", "8"])
        marked: list[str] = []

        async def _mark(order_id: str) -> None:
            marked.append(order_id)

        service = ExecutionService(
            order_port=port,
            tick_provider=lambda _contract, _account_id=None: _tick(),
            instruments={"rb": _instrument()},
            config=ExecutionConfig(timeout_seconds=0.01, poll_interval=0.001),
            cancel_marker=_mark,
        )
        result = await service.execute(_command(price_type=PriceType.MARKET))
        assert len(port.submitted) == 1
        assert port.cancelled == ["o1"]  # 执行器确实发出过撤单请求
        assert marked == []  # 但外部撤单不得写成 order.cancel.executor
        assert result.completed is False

    @pytest.mark.asyncio
    async def test_late_fill_before_cancel_confirmation_is_not_overfilled(self) -> None:
        """撤单后等终态再重发：迟到成交计入累计，第二轮只补剩余 5 手。"""
        port = DelayedCancelPort(["2", "8"], late_fill="3", delay=0.05)
        config = ExecutionConfig(
            timeout_seconds=0.01,
            poll_interval=0.005,
            cancel_confirm_seconds=0.5,
            max_attempts=3,
        )
        result = await _service(port, config).execute(_command("10", price_type=PriceType.MARKET))
        assert result.filled == Quantity(Decimal("10"))
        assert result.completed is True
        assert len(port.submitted) == 2
        # 旧实现会在迟到成交前就按 8 手重发 → 累计 13 手超量
        assert Decimal(port.submitted[1].quantity) == Decimal("5")

    @pytest.mark.asyncio
    async def test_unconfirmed_cancel_does_not_resubmit(self) -> None:
        """撤单没有终态/柜台确认时不得重发（宁可少开，不超量）。"""
        port = NeverFinalCancelPort(fill_plan=["0"])
        config = ExecutionConfig(
            timeout_seconds=0.01,
            poll_interval=0.005,
            cancel_confirm_seconds=0.05,
            max_attempts=3,
        )
        result = await _service(port, config).execute(_command("10", price_type=PriceType.MARKET))
        assert len(port.submitted) == 1
        assert result.filled == Quantity(Decimal("2"))
        assert result.completed is False
        assert result.remaining == Quantity(Decimal("8"))

    def test_sync_submit_waits_for_cancel_confirmation(self) -> None:
        """同步入口（策略管线）同样必须等撤单确认后再追单。"""
        port = DelayedCancelPort(["2", "8"], late_fill="3", delay=0.05)
        config = ExecutionConfig(
            timeout_seconds=0.01,
            poll_interval=0.005,
            cancel_confirm_seconds=0.5,
            max_attempts=3,
        )
        service = ExecutionService(
            port, lambda _c, _a=None: _tick(), {"rb": _instrument()}, config
        )
        service.submit(_command("10", price_type=PriceType.MARKET))
        assert len(port.submitted) == 2
        assert Decimal(port.submitted[1].quantity) == Decimal("5")
        total = sum((Decimal(order.filled_quantity) for order in port.orders.values()), Decimal("0"))
        assert total == Decimal("10")

    @pytest.mark.asyncio
    async def test_overfill_reports_p0_sink(self) -> None:
        """执行层发现超量时调用 P0 风险事件上报回调。"""
        port = FakeOrderPort(fill_plan=["10"])
        seen: list[dict[str, str]] = []
        service = ExecutionService(
            port,
            lambda _c, _a=None: _tick(),
            {"rb": _instrument()},
            overfill_sink=seen.append,
        )
        calls = 0

        def fake_round_filled(_orders: list[Order]) -> Decimal:
            nonlocal calls
            calls += 1
            return Decimal("0") if calls == 1 else Decimal("11")

        service._round_filled = fake_round_filled  # type: ignore[method-assign]
        await service.execute(_command("10", price_type=PriceType.MARKET))
        assert seen
        assert Decimal(seen[0]["filled"]) == Decimal("11")
        assert seen[0]["requested"] == "10"


class TestW206Observability:
    """W2-06：MARKET 追价的可观测性与 30s 终态预算（不改执行算法）。"""

    def test_default_chase_budget_fits_30_seconds(self) -> None:
        """最坏耗时 = 每轮等待 + 每轮撤单确认；默认参数必须 < 30s。"""
        config = ExecutionConfig()
        worst_case = (
            config.max_attempts * config.timeout_seconds
            + (config.max_attempts - 1) * config.cancel_confirm_seconds
        )
        assert worst_case < 30

    @pytest.mark.asyncio
    async def test_market_full_fill_terminal_within_requested(self) -> None:
        """MARKET 一轮全成交：终态、不超量、无残留活动单。"""
        port = FakeOrderPort(fill_plan=["10"])
        result = await _service(port).execute(_command("10", price_type=PriceType.MARKET))
        assert result.completed is True
        assert Decimal(result.filled) <= Decimal(result.requested)
        assert result.filled == Quantity(Decimal("10"))
        assert all(order.is_final for order in port.orders.values())
        assert [order for order in port.orders.values() if not order.is_final] == []

    @pytest.mark.asyncio
    async def test_market_give_up_leaves_no_active_order_and_not_overfilled(self) -> None:
        """达到最大轮次：只能少成交，所有轮次必须终态（柜台无残留挂单）。"""
        port = FakeOrderPort(fill_plan=["2", "3", "4"])
        config = ExecutionConfig(
            max_attempts=3,
            timeout_seconds=0.01,
            poll_interval=0.001,
            cancel_confirm_seconds=0.01,
        )
        result = await _service(port, config).execute(
            _command("10", price_type=PriceType.MARKET)
        )
        assert result.filled == Quantity(Decimal("9"))
        assert Decimal(result.filled) <= Decimal(result.requested)
        assert result.remaining == Quantity(Decimal("1"))
        assert result.completed is False
        assert all(order.is_final for order in port.orders.values())

    @pytest.mark.asyncio
    async def test_chase_logs_attempt_price_remaining_cancel_and_resubmit(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """日志必须可追溯：轮次/追价价/剩余量/撤单原因/重发标记/等待间隔。"""
        port = FakeOrderPort(fill_plan=["2", "8"])
        config = ExecutionConfig(
            timeout_seconds=0.01,
            poll_interval=0.001,
            cancel_confirm_seconds=0.05,
            max_attempts=3,
        )
        with caplog.at_level("INFO", logger=execution_module.__name__):
            result = await _service(port, config).execute(
                _command("10", price_type=PriceType.MARKET)
            )
        assert result.completed is True
        messages = [record.getMessage() for record in caplog.records]
        first = next(
            message
            for message in messages
            if "追价提交" in message and "attempt=1" in message
        )
        assert "resubmit=False" in first
        assert "remaining=10" in first
        assert "limit_price=3086" in first
        assert "wait_seconds=0.01" in first
        assert "cancel_confirm_seconds=0.05" in first
        second = next(
            message
            for message in messages
            if "追价提交" in message and "attempt=2" in message
        )
        assert "resubmit=True" in second
        assert "remaining=8" in second
        assert "limit_price=3088" in second
        cancel = next(message for message in messages if "撤单请求" in message)
        assert "reason=unfilled_after_wait" in cancel
        assert "attempt=1" in cancel
        done = next(message for message in messages if "追价结束" in message)
        assert "filled=10" in done
        assert "attempts=2" in done

    @pytest.mark.asyncio
    async def test_cancel_timeout_logs_reason_and_stops_resubmit(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """撤单未确认：日志含明确 reason，且不得重发订单。"""
        port = NeverFinalCancelPort(fill_plan=["0"])
        config = ExecutionConfig(
            timeout_seconds=0.01,
            poll_interval=0.001,
            cancel_confirm_seconds=0.01,
            max_attempts=3,
        )
        with caplog.at_level("WARNING", logger=execution_module.__name__):
            result = await _service(port, config).execute(
                _command("10", price_type=PriceType.MARKET)
            )
        assert len(port.submitted) == 1
        assert result.completed is False
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelname == "WARNING"
        ]
        assert any(
            "reason=cancel_confirm_timeout" in message
            and "attempt=1" in message
            and "wait_seconds=0.01" in message
            for message in warnings
        )

    def test_sync_chase_logs_round_fields(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """同步入口（策略管线）同样输出轮次/重发日志。"""
        port = FakeOrderPort(fill_plan=["2", "8"])
        config = ExecutionConfig(
            timeout_seconds=0.01,
            poll_interval=0.001,
            cancel_confirm_seconds=0.05,
            max_attempts=3,
        )
        with caplog.at_level("INFO", logger=execution_module.__name__):
            _service(port, config).submit(_command("10", price_type=PriceType.MARKET))
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "追价提交" in message
            and "attempt=1" in message
            and "remaining=10" in message
            for message in messages
        )
        assert any(
            "追价提交" in message
            and "attempt=2" in message
            and "resubmit=True" in message
            and "limit_price=3088" in message
            for message in messages
        )
        assert any(
            "追价结束" in message and "filled=10" in message and "attempts=2" in message
            for message in messages
        )
