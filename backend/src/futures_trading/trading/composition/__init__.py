"""组合根适配器（G-08-C）：把 execution / strategy 现有实现装配为 account 端口。"""

from __future__ import annotations

from .account_adapters import (
    ExecutionAccountSummary,
    StrategyAccountLifecycle,
)

__all__ = ["ExecutionAccountSummary", "StrategyAccountLifecycle"]
