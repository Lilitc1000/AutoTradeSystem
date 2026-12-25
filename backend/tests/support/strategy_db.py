"""策略应用模块测试库注入：统一 patch 所有持有 ``database`` 的模块。"""

from __future__ import annotations

import copy
from decimal import Decimal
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
from futures_trading.trading.application.strategy.universe import instance as strategy_universe_instance
from futures_trading.trading.application.strategy.universe import live_state as strategy_universe_live_state
from futures_trading.trading.application.strategy.universe import preview as strategy_universe_preview
from futures_trading.trading.application.strategy.universe import snapshots as strategy_universe_snapshots
from futures_trading.trading.infrastructure.persistence import models

CODE_CONTRACT_PLAN: dict[str, Any] = {
    "schema_version": 1,
    "source": "custom_code",
    "universe": {"mode": "symbols", "symbols": ["rb"]},
    "timeframes": {"execution": "1m", "evaluation": ["15m"]},
    "rules": [
        {
            "id": "demo",
            "name": "示例",
            "summary": "示例规则",
            "execution": {"timeframe": "1m", "mode": "next_open"},
        }
    ],
}


def code_contract_kwargs(
    source: str,
    *,
    rule_id: str = "demo",
    class_name: str = "Demo",
) -> dict[str, Any]:
    """构造当前 CODE 契约参数：PLAN + source_code + ``code.entrypoints``。"""
    return {
        "mode": "CODE",
        "plan": copy.deepcopy(CODE_CONTRACT_PLAN),
        "source_code": source,
        "code": {"entrypoints": {rule_id: class_name}},
    }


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
        strategy_universe_instance,
        strategy_universe_live_state,
        strategy_universe_preview,
        strategy_universe_snapshots,
    ):
        monkeypatch.setattr(module, "database", db)


async def seed_strategy_instance(
    db: Any,
    *,
    instance_id: str,
    owner_id: int | None = None,
    account_id: int | None = None,
    environment: str | None = None,
    status: str = "RUNNING",
) -> None:
    """落一个绑定账号的最小策略实例（strategy + instance 各一行）。

    仅用于账号切换/生命周期测试：策略名与 instance_id 同形，订阅固定
    ``rb@15m``，资金切片 100 万，不写版本/运行态。
    """
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id=f"stg-{instance_id}",
            name=instance_id,
            owner_id=owner_id,
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            models.StrategyInstance(
                instance_id=instance_id,
                owner_id=owner_id,
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                account_id=account_id,
                execution_environment=environment,
                status=status,
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
            )
        )
