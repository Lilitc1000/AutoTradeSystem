"""R-10 出口守卫（trade_gateway）：顺序、拒绝回执、审计与手工/平仓边界。

覆盖 R10-A9/A10/A13/A15：守卫在 permission_check 之后、reserve 之前；
拒绝不占幂等键、写 risk_events + audit_log + 策略 WARNING，并发布
``trade.order.status`` ERROR（含 error_code/risk_rule/risk_detail/msg）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as tg
from futures_trading.trading.application import margin_risk as mr
from futures_trading.trading.application.dtos import OrderCommand
from futures_trading.trading.domain.model.order import Direction, Offset, PriceType
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio

logger = logging.getLogger("test-r10")

CODE = "class Demo: pass"


class _Bus:
    def __init__(
        self,
        messages: list[tuple[str, dict[str, Any]]],
        *,
        fail_publish: bool = False,
    ) -> None:
        self._messages = messages
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.fail_publish = fail_publish

    async def subscribe(self, *_channels: str):
        for channel, payload in self._messages:
            yield channel, payload
        await asyncio.sleep(0)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        if self.fail_publish:
            raise RuntimeError("bus down")
        self.published.append((channel, payload))


class _Executor:
    def __init__(self, calls: list[str] | None = None) -> None:
        self.executed: list[OrderCommand] = []
        self._calls = calls

    async def execute(self, command: OrderCommand) -> SimpleNamespace:
        self.executed.append(command)
        if self._calls is not None:
            self._calls.append("execute")
        return SimpleNamespace(
            completed=True,
            requested=command.quantity,
            filled=command.quantity,
            remaining=Decimal("0"),
            avg_price=Decimal("3000"),
            attempts=1,
        )


def _payload(instance_id: str, *, offset: str = "OPEN", signal_id: str = "s-1") -> dict[str, Any]:
    return {
        "instance_id": instance_id,
        "contract": "m2701",
        "symbol": "m",
        "direction": "LONG",
        "offset": offset,
        "quantity": "1",
        "price_type": "LIMIT",
        "limit_price": "300000",
        "signal_id": signal_id,
        "account_id": 7,
    }


async def _seed_instance(
    db: Database,
    *,
    risk_limits: dict[str, object] | None = None,
) -> str:
    async with db.session() as session:
        user = models.WebUser(username="r10-guard", password_hash="x", role="user")
        session.add(user)
        await session.flush()
        strategy = models.Strategy(
            strategy_id="stg-guard",
            name="guard",
            owner_id=int(user.id),
            type="USER",
            universe=[],
            code=CODE,
            params_schema={},
            current_version=1,
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        version = models.StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params={},
            code=CODE,
            code_hash="h",
            params_schema={},
        )
        session.add(version)
        await session.flush()
        instance = models.StrategyInstance(
            instance_id="si-guard",
            owner_id=int(user.id),
            strategy_pk=strategy.id,
            strategy_version_pk=version.id,
            param_version=1,
            mode="SIM",
            status="RUNNING",
            subscriptions=[],
            state={},
            risk_limits=risk_limits
            if risk_limits is not None
            else mr.freeze_risk_limits(mr.parse_risk_config({}), version=1),
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
        )
        session.add(instance)
        await session.flush()
        return instance.instance_id


def _command(
    instance_id: str,
    *,
    offset: Offset = Offset.OPEN,
    price: str = "300000",
    price_type: PriceType = PriceType.LIMIT,
) -> OrderCommand:
    return OrderCommand(
        instance_id=instance_id,
        contract="m2701",
        symbol="m",
        direction=Direction.LONG,
        offset=offset,
        quantity=Quantity(Decimal("1")),
        price_type=price_type,
        limit_price=Price(Decimal(price)) if price_type is PriceType.LIMIT else None,
        signal_id="sig-1",
        account_id=7,
    )


async def _count(db: Database, model: Any, *where: Any) -> int:
    async with db.session() as session:
        stmt = select(model)
        for clause in where:
            stmt = stmt.where(clause)
        return len(list((await session.execute(stmt)).scalars().all()))


# ---------------------------------------------------------------- 顺序与回执
async def test_margin_denial_blocks_before_reserve_with_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A13/A15：拒绝发生在 reserve 之前，状态/风险事件/审计/策略日志齐全。"""
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    calls: list[str] = []
    bus = _Bus([(tg.ORDER_CHANNEL, _payload(instance_id))])
    executor = _Executor(calls)

    async def reserve(_command: OrderCommand) -> bool:
        calls.append("reserve")
        return True

    async def margin_check(_command: OrderCommand) -> mr.MarginDenial:
        calls.append("margin")
        return mr.MarginDenial(
            mr.R10_SYMBOL_MARGIN,
            "本单使 m 保证金占比达到 0.30000001，超过上限 0.3，已拒绝报单。",
            {
                "instance_id": instance_id,
                "symbol": "m",
                "contract": "m2701",
                "offset": "OPEN",
                "symbol_margin_after": "300000.01",
                "denominator": "1000000",
                "result": "DENIED",
            },
        )

    await tg._consume_orders(
        executor,
        bus,
        logger,
        reserve=reserve,
        margin_check=margin_check,
    )

    assert calls == ["margin"]
    assert executor.executed == []
    status = [payload for channel, payload in bus.published if channel == tg.STATUS_CHANNEL]
    assert len(status) == 1
    assert status[0]["status"] == "ERROR"
    assert status[0]["error_code"] == mr.R10_SYMBOL_MARGIN
    assert status[0]["risk_rule"] == mr.R10_SYMBOL_MARGIN
    assert "risk_detail" in status[0]
    assert "保证金占比" in status[0]["msg"]
    assert any(
        channel == f"{tg.STATUS_CHANNEL}.acct.7" for channel, _payload in bus.published
    )
    assert (
        await _count(
            db, models.RiskEvent, models.RiskEvent.rule == mr.R10_SYMBOL_MARGIN
        )
        == 1
    )
    assert (
        await _count(db, models.AuditLog, models.AuditLog.action == mr.R10_AUDIT_ACTION)
        == 1
    )
    assert (
        await _count(
            db,
            models.StrategyLog,
            models.StrategyLog.instance_id == instance_id,
        )
        == 1
    )


async def test_margin_runs_after_permission_and_before_reserve(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    calls: list[str] = []
    bus = _Bus([(tg.ORDER_CHANNEL, _payload(instance_id))])
    executor = _Executor(calls)

    async def permission(_command: OrderCommand) -> None:
        calls.append("permission")
        return None

    async def margin_check(_command: OrderCommand) -> None:
        calls.append("margin")
        return None

    async def reserve(_command: OrderCommand) -> bool:
        calls.append("reserve")
        return True

    await tg._consume_orders(
        executor,
        bus,
        logger,
        permission_check=permission,
        reserve=reserve,
        margin_check=margin_check,
    )
    assert calls == ["permission", "margin", "reserve", "execute"]


async def test_margin_guard_exception_fails_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg, "database", db)
    bus = _Bus([(tg.ORDER_CHANNEL, _payload("si-guard"))])
    executor = _Executor()
    reserved: list[str] = []

    async def margin_check(_command: OrderCommand) -> None:
        raise RuntimeError("db down")

    async def reserve(_command: OrderCommand) -> bool:
        reserved.append("reserve")
        return True

    await tg._consume_orders(
        executor,
        bus,
        logger,
        reserve=reserve,
        margin_check=margin_check,
    )
    assert reserved == []
    assert executor.executed == []
    status = [payload for channel, payload in bus.published if channel == tg.STATUS_CHANNEL]
    assert status[0]["error_code"] == mr.R10_DATA_UNAVAILABLE


async def test_rejection_does_not_consume_idempotency_key(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A10：第一次拒绝未占位；同 signal_id 第二次可正常执行。"""
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    bus = _Bus(
        [
            (tg.ORDER_CHANNEL, _payload(instance_id)),
            (tg.ORDER_CHANNEL, _payload(instance_id)),
        ]
    )
    executor = _Executor()
    attempts: list[int] = []
    reserved: list[str] = []

    async def margin_check(_command: OrderCommand) -> mr.MarginDenial | None:
        attempts.append(1)
        if len(attempts) == 1:
            return mr.MarginDenial(
                mr.R10_SYMBOL_MARGIN, "拒绝", {"instance_id": instance_id}
            )
        return None

    async def reserve(_command: OrderCommand) -> bool:
        reserved.append("reserve")
        return True

    await tg._consume_orders(
        executor,
        bus,
        logger,
        reserve=reserve,
        margin_check=margin_check,
    )
    assert len(attempts) == 2
    assert len(reserved) == 1
    assert len(executor.executed) == 1
    statuses = [payload for channel, payload in bus.published if channel == tg.STATUS_CHANNEL]
    assert not any("DUPLICATE_ORDER" in str(payload.get("msg")) for payload in statuses)


# ---------------------------------------------------------------- 手工/平仓边界
async def test_manual_and_close_are_not_evaluated() -> None:
    """R10-A9：手工单/平仓单不进入 R-10（也不产生 A7 审计）。"""
    assert (
        await tg._order_margin_check(
            _command("manual"),
            quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
            main_contract=lambda _symbol: "",
        )
        is None
    )
    assert (
        await tg._order_margin_check(
            _command("", offset=Offset.CLOSE),
            quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
            main_contract=lambda _symbol: "",
        )
        is None
    )


async def test_order_margin_check_returns_denial_from_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    denial = await tg._order_margin_check(
        _command(instance_id, price="300000.01"),
        quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
        main_contract=lambda _symbol: "",
    )
    assert denial is not None
    assert denial.error_code == mr.R10_SYMBOL_MARGIN


async def test_order_margin_check_missing_frozen_config(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg, "database", db)
    await _seed_instance(db)
    async with db.session() as session:
        from sqlalchemy import update

        await session.execute(
            update(models.StrategyInstance)
            .where(models.StrategyInstance.instance_id == "si-guard")
            .values(risk_limits=None)
        )
    denial = await tg._order_margin_check(
        _command("si-guard"),
        quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
        main_contract=lambda _symbol: "",
    )
    assert denial is not None
    assert denial.error_code == mr.R10_DATA_UNAVAILABLE


async def test_order_margin_check_allows_below_limit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    assert (
        await tg._order_margin_check(
            _command(instance_id, price="299999"),
            quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
            main_contract=lambda _symbol: "",
        )
        is None
    )


async def _production_margin(command: OrderCommand):
    return await tg._order_margin_check(
        command,
        quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
        main_contract=lambda _symbol: "",
    )


async def test_publish_failure_does_not_break_order_loop(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """严重问题 2：拒绝回执发布异常只告警，消费循环不退出、拒绝结果保持。"""
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    bus = _Bus(
        [(tg.ORDER_CHANNEL, _payload(instance_id))],
        fail_publish=True,
    )
    executor = _Executor()

    async def margin_check(_command: OrderCommand) -> mr.MarginDenial:
        return mr.MarginDenial(
            mr.R10_SYMBOL_MARGIN,
            "拒绝",
            {"instance_id": instance_id, "result": "DENIED"},
        )

    await tg._consume_orders(
        executor, bus, logger, margin_check=margin_check
    )
    assert executor.executed == []
    assert (
        await _count(
            db, models.RiskEvent, models.RiskEvent.rule == mr.R10_SYMBOL_MARGIN
        )
        == 1
    )
    assert (
        await _count(db, models.AuditLog, models.AuditLog.action == mr.R10_AUDIT_ACTION)
        == 1
    )


async def test_a4_market_without_quote_through_consumer(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A4 出口层：市价开仓无 md:last → R10_DATA_UNAVAILABLE，不下发柜台。"""
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    payload = _payload(instance_id)
    payload["price_type"] = "MARKET"
    payload.pop("limit_price", None)
    bus = _Bus([(tg.ORDER_CHANNEL, payload)])
    executor = _Executor()

    await tg._consume_orders(
        executor, bus, logger, margin_check=_production_margin
    )
    assert executor.executed == []
    status = [item for channel, item in bus.published if channel == tg.STATUS_CHANNEL]
    assert status[0]["status"] == "ERROR"
    assert status[0]["error_code"] == mr.R10_DATA_UNAVAILABLE


async def test_a5_stale_quote_at_gateway(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A5 出口层：行情过期 → R10_DATA_UNAVAILABLE。"""
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    stale = {
        "ts": (datetime.now() - timedelta(seconds=121)).isoformat(),
        "last": "300000",
        "contract": "m2701",
    }
    denial = await tg._order_margin_check(
        _command(instance_id, price_type=PriceType.MARKET),
        quote_payload=lambda _symbol, _contract=None, _account_id=None: stale,
        main_contract=lambda _symbol: "",
    )
    assert denial is not None
    assert denial.error_code == mr.R10_DATA_UNAVAILABLE
    assert "过期" in denial.message


async def test_a6_missing_metadata_at_gateway(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A6 出口层：乘数/保证金率缺失 → R10_DATA_UNAVAILABLE。"""
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)

    def _missing(_symbol: str) -> object:
        raise KeyError("no metadata")

    monkeypatch.setattr(mr, "get_instrument", _missing)
    denial = await tg._order_margin_check(
        _command(instance_id),
        quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
        main_contract=lambda _symbol: "",
    )
    assert denial is not None
    assert denial.error_code == mr.R10_DATA_UNAVAILABLE


async def test_manual_order_produces_no_r10_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A9：手工单不评估 R-10，也不产生 risk_events/audit。"""
    monkeypatch.setattr(tg, "database", db)
    bus = _Bus([(tg.ORDER_CHANNEL, _payload("manual"))])
    executor = _Executor()

    await tg._consume_orders(
        executor, bus, logger, margin_check=_production_margin
    )
    assert len(executor.executed) == 1
    assert (
        await _count(
            db,
            models.RiskEvent,
            models.RiskEvent.rule.like("R10_%"),
        )
        == 0
    )
    assert (
        await _count(db, models.AuditLog, models.AuditLog.action == mr.R10_AUDIT_ACTION)
        == 0
    )


async def test_exact_symbol_limit_passes_at_gateway(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A1 出口层：等于单品种上限通过。"""
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    assert (
        await tg._order_margin_check(
            _command(instance_id, price="300000"),
            quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
            main_contract=lambda _symbol: "",
        )
        is None
    )


async def test_one_unit_over_limit_rejected_at_gateway(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A2 出口层：超 1 个最小单位拒绝。"""
    monkeypatch.setattr(tg, "database", db)
    instance_id = await _seed_instance(db)
    denial = await tg._order_margin_check(
        _command(instance_id, price="300000.01"),
        quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
        main_contract=lambda _symbol: "",
    )
    assert denial is not None
    assert denial.error_code == mr.R10_SYMBOL_MARGIN
