"""组合根适配器（G-08-C/G）：把 execution/settlement/strategy 实现装配为端口。"""

from __future__ import annotations

from .account_adapters import (
    ExecutionAccountSummary,
    StrategyAccountLifecycle,
)
from .risk_adapters import configure_risk_ports

__all__ = [
    "ExecutionAccountSummary",
    "StrategyAccountLifecycle",
    "configure_risk_ports",
]
