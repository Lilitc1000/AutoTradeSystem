"""trade_gateway 测试辅助：outbox 消费下沉后的模块 database/状态桩 patch。

``consume_orders`` 及拒绝/状态回执已移到 ``trading.application`` 各模块，
每个模块持有自己的 ``database`` 引用；测试必须同步 patch 这些实际模块，
否则会绕过用例注入的测试库或 fake outbox 表。
"""

from __future__ import annotations

from typing import Any

from futures_trading.processes import trade_gateway
from futures_trading.trading.application.execution import (
    order_outbox_consumer,
    outbox_cancel_execution,
    outbox_consume_status,
    outbox_consumer_support,
    outbox_order_execution,
)
from futures_trading.trading.application.execution.outbox_consumer_support import (
    payload_to_command as payload_to_command,
)
from futures_trading.trading.application.execution.outbox_consumer_support import (
    publish_status as publish_status,
)


def patch_gateway_db(monkeypatch: Any, db: Any) -> None:
    """把 gateway 及其下沉模块的 ``database`` 统一指到用例测试库。"""
    for module in (
        trade_gateway,
        outbox_order_execution,
        outbox_cancel_execution,
        outbox_consume_status,
        outbox_consumer_support,
    ):
        monkeypatch.setattr(module, "database", db)


def stub_outbox_store(
    monkeypatch: Any, get_outbox: Any, noop: Any
) -> None:
    """fake outbox 行读取与状态写回（不连 outbox 表）。"""
    monkeypatch.setattr(order_outbox_consumer, "get_outbox", get_outbox)
    for name in ("mark_outbox_ack", "mark_outbox_reject", "mark_outbox_dead"):
        monkeypatch.setattr(outbox_order_execution, name, noop)
