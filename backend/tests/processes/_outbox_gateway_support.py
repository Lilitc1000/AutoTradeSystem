"""trade_gateway 测试辅助：outbox 消费下沉后的模块 database/状态桩 patch。

``consume_orders`` 及拒绝/状态回执已移到 ``trading.application`` 各模块，
每个模块持有自己的 ``database`` 引用；测试必须同步 patch 这些实际模块，
否则会绕过用例注入的测试库或 fake outbox 表。
"""

from __future__ import annotations

from typing import Any

from futures_trading.common.order_contract import Direction, Offset, make_idempotency_key
from futures_trading.common.order_dto import OrderCommand
from futures_trading.processes import (
    trade_gateway,
    trade_gateway_guards,
    trade_gateway_helpers,
    trade_gateway_margin,
    trade_gateway_protective_execute,
    trade_gateway_protective_recovery,
    trade_gateway_protective_trigger,
    trade_gateway_reconcile,
    trade_gateway_session_resync,
    trade_gateway_settlement_fetch,
    trade_gateway_support,
)
from futures_trading.trading.application.execution import (
    order_outbox_consumer,
    outbox_cancel_execution,
    outbox_consume_status,
    outbox_consumer_support,
    outbox_order_execution,
)
from futures_trading.trading.application.execution.outbox_consumer_support import (
    payload_to_command as strict_payload_to_command,
)
from futures_trading.trading.application.execution.outbox_consumer_support import (
    publish_status as publish_status,
)


def with_key(payload: dict[str, Any]) -> dict[str, Any]:
    """按协议补齐幂等键（模拟真实 outbox 信封；生产入口对缺失键 fail-closed）。

    字段本身非法（如 direction=SIDEWAYS）时无法计算键，保持原样交给消费端
    按“坏 payload”丢弃。
    """
    if payload.get("idempotency_key") not in (None, ""):
        return payload
    try:
        key = make_idempotency_key(
            str(payload.get("instance_id", "")),
            str(payload.get("signal_id") or ""),
            Direction(str(payload.get("direction", "LONG"))),
            Offset(str(payload.get("offset", "OPEN"))),
            str(payload.get("contract", "")),
            str(payload["round_id"]) if payload.get("round_id") else None,
        )
    except ValueError:
        return payload
    return {**payload, "idempotency_key": key}


def payload_to_command(payload: dict[str, object]) -> OrderCommand:
    """测试便捷：缺幂等键时按协议计算补齐后再走严格入口。

    严格语义（缺失即拒绝）由
    ``test_trade_gateway_compat_removal.test_payload_without_idempotency_key_is_rejected``
    直接断言。
    """
    return strict_payload_to_command(with_key(dict(payload)))


def patch_gateway_db(monkeypatch: Any, db: Any) -> None:
    """把 gateway 及其下沉模块的 ``database`` 统一指到用例测试库。"""
    for module in (
        trade_gateway,
        trade_gateway_guards,
        trade_gateway_helpers,
        trade_gateway_margin,
        trade_gateway_reconcile,
        trade_gateway_support,
        outbox_order_execution,
        outbox_cancel_execution,
        outbox_consume_status,
        outbox_consumer_support,
    ):
        monkeypatch.setattr(module, "database", db)
    # LF7-A/B：保护单 mixin 只经主模块 ``_persist_risk_event`` 写库，自身没有
    # ``database`` 全局；仍登记为 patch 目标以覆盖后续迁移，属性缺失不报错。
    for module in (
        trade_gateway_protective_execute,
        trade_gateway_protective_recovery,
        trade_gateway_protective_trigger,
        trade_gateway_session_resync,
        trade_gateway_settlement_fetch,
    ):
        monkeypatch.setattr(module, "database", db, raising=False)


def stub_outbox_store(monkeypatch: Any, get_outbox: Any, noop: Any) -> None:
    """fake outbox 行读取与状态写回（不连 outbox 表）。"""
    monkeypatch.setattr(order_outbox_consumer, "get_outbox", get_outbox)
    for name in ("mark_outbox_ack", "mark_outbox_reject", "mark_outbox_dead"):
        monkeypatch.setattr(outbox_order_execution, name, noop)
