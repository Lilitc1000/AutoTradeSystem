"""market_data application 公开入口（G-08-D）。

跨域/ router / processes 只从本包根导入以下稳定 API：
- 订阅需求注册表：``CtpSubscriptionRegistry`` 与相关 DTO/来源常量；
- 主力合约解析：``resolve`` / ``snapshot`` / ``update`` / ``refresh`` /
  ``rule_contract`` / ``main_contract_rows``。

子模块是实现细节，不得从包外直接 import；旧平铺路径已删除、无 shim。
"""

from __future__ import annotations

from .main_contracts import (
    main_contract_rows,
    refresh,
    resolve,
    rule_contract,
    snapshot,
    update,
)
from .subscription_registry import (
    MANUAL_VIEW,
    PENDING_ORDER,
    PERSISTENT_SOURCES,
    POSITION,
    PROTECTIVE,
    RETIRABLE_SOURCES,
    SOURCES,
    STRATEGY,
    AccountRetirement,
    ContractDemand,
    CtpSubscriptionRegistry,
    InMemorySubscriptionStore,
    SubscriptionDelta,
    SubscriptionPlan,
    SubscriptionStore,
    normalize_contract,
)

__all__ = [
    "MANUAL_VIEW",
    "PENDING_ORDER",
    "PERSISTENT_SOURCES",
    "POSITION",
    "PROTECTIVE",
    "RETIRABLE_SOURCES",
    "SOURCES",
    "STRATEGY",
    "AccountRetirement",
    "ContractDemand",
    "CtpSubscriptionRegistry",
    "InMemorySubscriptionStore",
    "SubscriptionDelta",
    "SubscriptionPlan",
    "SubscriptionStore",
    "main_contract_rows",
    "normalize_contract",
    "refresh",
    "resolve",
    "rule_contract",
    "snapshot",
    "update",
]
