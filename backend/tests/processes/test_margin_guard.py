"""R-10 出口守卫（trade_gateway）：顺序、拒绝回执、审计与手工/平仓边界。

覆盖 R10-A9/A10/A13/A15：守卫在 permission_check 之后、reserve 之前；
拒绝不占幂等键、写 risk_events + audit_log + 策略 WARNING，并发布
``trade.order.status`` ERROR（含 error_code/risk_rule/risk_detail/msg）。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as tg
from futures_trading.trading.application import margin_risk as mr
from futures_trading.trading.application import order_outbox_consumer as outbox_consumer_module
from futures_trading.trading.application import (
    outbox_cancel_execution,
    outbox_consumer_support,
    outbox_order_execution,
)
from futures_trading.trading.application import (
    outbox_consume_status as outbox_consume_status_module,
)
from futures_trading.trading.application.dtos import OrderCommand
from futures_trading.trading.application.order_outbox_consumer import consume_orders
from futures_trading.trading.application.outbox_consumer_support import STATUS_CHANNEL
from futures_trading.trading.domain.model.order import Direction, Offset, PriceType
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio

logger = logging.getLogger("test-r10")


def _patch_gateway_db(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    """outbox 消费已下沉 application：同步 patch 各实际模块的 database。"""
    monkeypatch.setattr(tg, "database", db)
    for module in (
        outbox_order_execution,
        outbox_cancel_execution,
        outbox_consume_status_module,
        outbox_consumer_support,
    ):
        monkeypatch.setattr(module, "database", db)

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


_OUTBOX_ROWS: dict[str, Any] = {}


def _outbox_row(payload: dict[str, Any], outbox_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        outbox_id=outbox_id,
        status="PUBLISHED",
        result_code=None,
        account_id=payload.get("account_id"),
        expires_at=datetime.now(UTC) + timedelta(seconds=60),
        source=str(payload.get("source") or "MANUAL"),
        order_id=payload.get("order_id"),
        batch_id=payload.get("batch_id"),
        signal_id=payload.get("signal_id"),
        instance_id=payload.get("instance_id"),
        quantity=payload.get("quantity"),
        payload=payload,
    )


def _payload(instance_id: str, *, offset: str = "OPEN", signal_id: str = "s-1") -> dict[str, Any]:
    outbox_id = f"ob-{uuid4().hex}"
    payload = {
        "outbox_id": outbox_id,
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
        # R-10 单测只验证出口守卫；用 MANUAL 绕过策略 intent 门控。
        "source": "MANUAL",
    }
    _OUTBOX_ROWS[outbox_id] = _outbox_row(payload, outbox_id)
    return payload


@pytest.fixture(autouse=True)
def _stub_outbox_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """O4-D：gateway 只接受 outbox 信封；本文件用 fake 行，不连 outbox 表。"""
    _OUTBOX_ROWS.clear()

    async def _get(outbox_id: str) -> Any:
        return _OUTBOX_ROWS.get(outbox_id)

    async def _noop(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(outbox_consumer_module, "get_outbox", _get)
    for name in ("mark_outbox_ack", "mark_outbox_reject", "mark_outbox_dead"):
        monkeypatch.setattr(outbox_order_execution, name, _noop)


async def _seed_cost_profile(db: Database) -> None:
    """m 品种级成本配置（RC-D：R-10 保证金只读 profile）。"""
    async with db.session() as session:
        session.add(
            models.InstrumentCostProfile(
                symbol="m",
                effective_from=date(2020, 1, 1),
                exchange="DCE",
                commission_mode="PER_LOT",
                open_per_lot=Decimal("1"),
                close_today_per_lot=Decimal("1"),
                close_yesterday_per_lot=Decimal("1"),
                margin_exchange_rate=Decimal("0.10"),
                source="EXCHANGE_DEFAULT",
                version=1,
            )
        )


async def _seed_instance(
    db: Database,
    *,
    risk_limits: dict[str, object] | None = None,
) -> str:
    await _seed_cost_profile(db)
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


class _AlertCommitFailDatabase:
    """R-10 只读会话正常提交；一旦会话内有新增行（告警）则提交失败。

    复现 P0：告警与 R-10 共用会话时，告警写库失败会被外层 except 误判为
    风控数据不可用，从而拒绝已通过 R-10 的报单。
    """

    def __init__(self, inner: Database) -> None:
        self._inner = inner

    @asynccontextmanager
    async def session(self):  # type: ignore[no-untyped-def]
        async with self._inner.session() as session:
            yield session
            if session.new:
                raise RuntimeError("alert commit failed")


async def _seed_drift_trade(db: Database, instance_id: str) -> None:
    """本地 30 万占用 vs 柜台 60 万 CurrMargin（偏差 50%）。"""
    async with db.session() as session:
        if await session.get(models.TradeAccount, 7) is None:
            session.add(
                models.TradeAccount(
                    id=7,
                    name="acct-7",
                    user_id="u7",
                    encrypted_password="x",
                    md_front="tcp://127.0.0.1:1",
                    trade_front="tcp://127.0.0.1:1",
                )
            )
            await session.flush()
        order = models.Order(
            order_id="o-drift",
            idempotency_key="k-drift",
            instance_id=instance_id,
            account_id=7,
            contract="m2701",
            symbol="m",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal("150000"),
            status="FILLED",
            filled_quantity=Decimal("1"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=Decimal("1"),
                price=Decimal("150000"),
                commission=Decimal("0"),
                ts=datetime.now(),
            )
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
    _patch_gateway_db(monkeypatch, db)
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

    await consume_orders(
        executor,
        bus,
        logger,
        reserve=reserve,
        margin_check=margin_check,
    )

    assert calls == ["margin"]
    assert executor.executed == []
    status = [payload for channel, payload in bus.published if channel == STATUS_CHANNEL]
    assert len(status) == 1
    assert status[0]["status"] == "ERROR"
    assert status[0]["error_code"] == mr.R10_SYMBOL_MARGIN
    assert status[0]["risk_rule"] == mr.R10_SYMBOL_MARGIN
    assert "risk_detail" in status[0]
    assert "保证金占比" in status[0]["msg"]
    assert any(
        channel == f"{STATUS_CHANNEL}.acct.7" for channel, _payload in bus.published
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
    _patch_gateway_db(monkeypatch, db)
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

    await consume_orders(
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
    _patch_gateway_db(monkeypatch, db)
    bus = _Bus([(tg.ORDER_CHANNEL, _payload("si-guard"))])
    executor = _Executor()
    reserved: list[str] = []

    async def margin_check(_command: OrderCommand) -> None:
        raise RuntimeError("db down")

    async def reserve(_command: OrderCommand) -> bool:
        reserved.append("reserve")
        return True

    await consume_orders(
        executor,
        bus,
        logger,
        reserve=reserve,
        margin_check=margin_check,
    )
    assert reserved == []
    assert executor.executed == []
    status = [payload for channel, payload in bus.published if channel == STATUS_CHANNEL]
    assert status[0]["error_code"] == mr.R10_DATA_UNAVAILABLE


async def test_rejection_does_not_consume_idempotency_key(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A10：第一次拒绝未占位；同 signal_id 第二次可正常执行。"""
    _patch_gateway_db(monkeypatch, db)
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

    await consume_orders(
        executor,
        bus,
        logger,
        reserve=reserve,
        margin_check=margin_check,
    )
    assert len(attempts) == 2
    assert len(reserved) == 1
    assert len(executor.executed) == 1
    statuses = [payload for channel, payload in bus.published if channel == STATUS_CHANNEL]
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


async def test_margin_drift_warns_without_blocking(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RC-D：本地 profile 估算与柜台 CurrMargin 偏差 >10% 只写 P1，不阻断。"""
    _patch_gateway_db(monkeypatch, db)
    instance_id = await _seed_instance(db)
    await _seed_drift_trade(db, instance_id)

    async def _funds(_account_id: int) -> dict[str, object]:
        return {"Balance": "1000000", "Available": "500000", "CurrMargin": "600000"}

    denial = await tg._order_margin_check(
        _command(instance_id, price="100000"),
        quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
        main_contract=lambda _symbol: "",
        account_funds=_funds,
    )
    assert denial is None  # 只告警，不阻断
    assert (
        await _count(
            db, models.RiskEvent, models.RiskEvent.rule == tg.MARGIN_ESTIMATE_DRIFT
        )
        == 1
    )
    assert (
        await _count(
            db,
            models.AuditLog,
            models.AuditLog.action == tg.MARGIN_DRIFT_AUDIT_ACTION,
        )
        == 1
    )


async def test_margin_drift_alert_write_failure_still_allows_order(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：偏差告警独立事务；写库失败只记日志，R-10 已通过的单必须放行。"""
    _patch_gateway_db(monkeypatch, _AlertCommitFailDatabase(db))
    instance_id = await _seed_instance(db)
    await _seed_drift_trade(db, instance_id)

    async def _funds(_account_id: int) -> dict[str, object]:
        return {"Balance": "1000000", "Available": "500000", "CurrMargin": "600000"}

    denial = await tg._order_margin_check(
        _command(instance_id, price="100000"),
        quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
        main_contract=lambda _symbol: "",
        account_funds=_funds,
    )
    assert denial is None  # 告警失败不得转成 R10_DATA_UNAVAILABLE
    assert (
        await _count(
            db, models.RiskEvent, models.RiskEvent.rule == tg.MARGIN_ESTIMATE_DRIFT
        )
        == 0
    )


async def test_order_margin_check_returns_denial_from_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_gateway_db(monkeypatch, db)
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
    _patch_gateway_db(monkeypatch, db)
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
    _patch_gateway_db(monkeypatch, db)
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
    _patch_gateway_db(monkeypatch, db)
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

    await consume_orders(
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
    _patch_gateway_db(monkeypatch, db)
    instance_id = await _seed_instance(db)
    payload = _payload(instance_id)
    payload["price_type"] = "MARKET"
    payload.pop("limit_price", None)
    bus = _Bus([(tg.ORDER_CHANNEL, payload)])
    executor = _Executor()

    await consume_orders(
        executor, bus, logger, margin_check=_production_margin
    )
    assert executor.executed == []
    status = [item for channel, item in bus.published if channel == STATUS_CHANNEL]
    assert status[0]["status"] == "ERROR"
    assert status[0]["error_code"] == mr.R10_DATA_UNAVAILABLE


async def test_a5_stale_quote_at_gateway(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A5 出口层：行情过期 → R10_DATA_UNAVAILABLE。"""
    _patch_gateway_db(monkeypatch, db)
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
    _patch_gateway_db(monkeypatch, db)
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
    _patch_gateway_db(monkeypatch, db)
    bus = _Bus([(tg.ORDER_CHANNEL, _payload("manual"))])
    executor = _Executor()

    await consume_orders(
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
    _patch_gateway_db(monkeypatch, db)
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
    _patch_gateway_db(monkeypatch, db)
    instance_id = await _seed_instance(db)
    denial = await tg._order_margin_check(
        _command(instance_id, price="300000.01"),
        quote_payload=lambda _symbol, _contract=None, _account_id=None: None,
        main_contract=lambda _symbol: "",
    )
    assert denial is not None
    assert denial.error_code == mr.R10_SYMBOL_MARGIN
