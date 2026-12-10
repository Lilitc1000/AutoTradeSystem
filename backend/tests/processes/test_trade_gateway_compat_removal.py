"""trade_gateway 协议 fail-closed 回归：幂等键缺失与无账号配置。

职责：验证生产入口不再为缺失幂等键回退计算值，且无 active/retained
账号时不得回退 ``.env`` SimNow 配置。用例从存量冻结文件
``test_trade_gateway.py`` 拆出以控制文件体量，语义保持不变。
"""

from __future__ import annotations

from typing import Any

import pytest

from futures_trading.processes.trade_gateway import TradeGateway
from futures_trading.trading.application.account import service as account_service_module
from futures_trading.trading.infrastructure.ctp import adapters as adapters_module

from ._outbox_gateway_support import strict_payload_to_command

PAYLOAD: dict[str, object] = {
    "instance_id": "i1",
    "contract": "rb2701",
    "symbol": "rb",
    "direction": "SHORT",
    "offset": "CLOSE_TODAY",
    "quantity": "3",
    "price_type": "LIMIT",
    "limit_price": "3067",
    "signal_id": "s-1",
}


def test_payload_without_idempotency_key_is_rejected() -> None:
    """缺幂等键 = 旧发送端/伪造信封，fail-closed 丢弃（不再按计算值回退）。"""
    with pytest.raises(ValueError, match="缺少 idempotency_key"):
        strict_payload_to_command({**PAYLOAD, "quantity": 1})


async def test_active_configs_without_accounts_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 active/retained 账号时不得回退 .env SimNow，直接返回空配置。"""
    gateway = TradeGateway([], dry_run=True)

    async def no_configs(_self: object) -> tuple[list[dict[str, Any]], object]:
        return [], object()

    def no_env_fallback(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("无账号时不得回退 .env SimNow 配置")

    monkeypatch.setattr(
        account_service_module.AccountService, "runtime_configs_with_state", no_configs
    )
    monkeypatch.setattr(adapters_module.CtpConfig, "from_settings", no_env_fallback)
    try:
        assert await gateway._active_configs() == []  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
