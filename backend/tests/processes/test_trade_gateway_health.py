"""trade_gateway 心跳依赖健康测试（不触真实 DB）。"""

from __future__ import annotations

from typing import Any

import pytest

from futures_trading.processes import trade_gateway as tg_module


class _Session:
    async def execute(self, _statement: Any) -> None:
        return None


class _SessionCtx:
    async def __aenter__(self) -> _Session:
        return _Session()

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _OkDB:
    def session(self) -> _SessionCtx:
        return _SessionCtx()


class _BadDB:
    def session(self) -> Any:
        raise OSError("db down")


@pytest.mark.asyncio
async def test_trade_gateway_heartbeat_dependency_requires_database(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = tg_module.TradeGateway([], dry_run=True)
    try:
        monkeypatch.setattr(tg_module, "database", _OkDB())
        assert await gateway._heartbeat_dependencies_ok() is True
        monkeypatch.setattr(tg_module, "database", _BadDB())
        assert await gateway._heartbeat_dependencies_ok() is False
    finally:
        gateway._quote_redis.close()
