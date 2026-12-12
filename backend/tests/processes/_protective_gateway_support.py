"""保护单 tick 执行测试辅助：dry-run 网关 + 固定行情注入。

``TradeGateway._check_protectives`` 的用例都要构造 dry-run 网关并把
``_protective_tick`` 固定成同一份行情；下沉到本模块，避免
``test_trade_gateway`` / ``test_protective_engine`` 各自重复 20 行 setup。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.types import Price, Quantity
from futures_trading.processes.trade_gateway import TradeGateway


def _utc_now() -> datetime:
    """默认 tick 时间：与既有 CTP-D 用例一致使用 UTC。"""
    return datetime.now(UTC)


@asynccontextmanager
async def protective_gateway(
    monkeypatch: pytest.MonkeyPatch,
    account_id: int,
    *,
    now: Callable[[], datetime] = _utc_now,
) -> AsyncIterator[TradeGateway]:
    """构造 dry-run 网关并注入固定 rb 行情；退出时关闭 quote redis。"""
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        yield gateway
    finally:
        gateway._quote_redis.close()
