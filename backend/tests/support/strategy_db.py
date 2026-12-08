"""策略应用模块测试库注入：统一 patch 所有持有 ``database`` 的模块。"""

from __future__ import annotations

from typing import Any

from futures_trading.trading.application.account import quota as quota_service
from futures_trading.trading.application.strategy import catalog as strategy_catalog
from futures_trading.trading.application.strategy import intent as strategy_intent_service
from futures_trading.trading.application.strategy import version as strategy_version_service
from futures_trading.trading.application.strategy.instance import batch as strategy_instance_batch
from futures_trading.trading.application.strategy.instance import lifecycle as strategy_instance_lifecycle
from futures_trading.trading.application.strategy.instance import query as strategy_instance_query
from futures_trading.trading.application.strategy.instance import service as strategy_instance_service
from futures_trading.trading.application.strategy.live import (
    strategy_runtime_observation as strategy_runtime_observation,
)
from futures_trading.trading.application.strategy.state import payload as strategy_state_payload
from futures_trading.trading.application.strategy.state import service as strategy_state_service


def patch_strategy_service_db(monkeypatch: Any, db: Any) -> None:
    """把策略相关 application 模块的 ``database`` 指到用例测试库。"""
    for module in (
        strategy_catalog,
        strategy_instance_batch,
        strategy_instance_query,
        strategy_instance_lifecycle,
        strategy_instance_service,
        strategy_runtime_observation,
        strategy_state_payload,
        strategy_state_service,
        strategy_version_service,
        quota_service,
        strategy_intent_service,
    ):
        monkeypatch.setattr(module, "database", db)
