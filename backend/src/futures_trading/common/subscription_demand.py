"""行情订阅需求 kernel 契约（G-08-D / E22）。

职责：定义 CTP 动态订阅的来源常量、跨域 DTO 与 ``SubscriptionDemandPort``，
供 infrastructure 的 ``ctp.subscription_manager`` 只依赖契约而不再 import
application 的注册表实现（E22）。

边界：
- 本模块只含常量和纯数据结构，不 import 任何 application / infrastructure；
- 实现仍在 ``trading/application/market_data/subscription_registry.py``，
  processes 负责构造并注入；
- 常量、DTO 字段与默认值、序列化语义与原 application 注册表逐字等价。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

POSITION = "POSITION"
STRATEGY = "STRATEGY"
PROTECTIVE = "PROTECTIVE"
PENDING_ORDER = "PENDING_ORDER"
MANUAL_VIEW = "MANUAL_VIEW"

SOURCES = frozenset({POSITION, STRATEGY, PROTECTIVE, PENDING_ORDER, MANUAL_VIEW})
# 账号切换/停用时可移除的来源；持仓/保护单/未完成委托是硬保留（设计 §8.2/§10.2）。
RETIRABLE_SOURCES = frozenset({STRATEGY, MANUAL_VIEW})
PERSISTENT_SOURCES = frozenset({POSITION, STRATEGY, PROTECTIVE, PENDING_ORDER})

DEFAULT_UNSUB_GRACE_SECONDS = 300
DEFAULT_MANUAL_VIEW_TTL_SECONDS = 60


def normalize_contract(value: object) -> str:
    """统一合约键：去交易所前缀（``SHFE.rb2701`` → ``rb2701``）。"""
    text = str(value or "").strip()
    return text.split(".")[-1] if "." in text else text


@dataclass(frozen=True)
class SubscriptionDelta:
    """一次来源更新带来的引用变化（用于日志/验收，不直接驱动退订）。"""

    to_subscribe: tuple[str, ...] = ()
    to_unsubscribe: tuple[str, ...] = ()
    empty: bool = True


@dataclass(frozen=True)
class SubscriptionPlan:
    """某账号当前的订阅计划（md_gateway 按它对齐 CTP 会话）。"""

    account_id: int
    contracts: tuple[str, ...] = ()
    active: tuple[str, ...] = ()
    sources: Mapping[str, frozenset[str]] = field(default_factory=dict)
    to_subscribe: tuple[str, ...] = ()
    to_unsubscribe: tuple[str, ...] = ()
    empty: bool = True

    @property
    def wanted(self) -> frozenset[str]:
        return frozenset(self.contracts)


@dataclass(frozen=True)
class AccountRetirement:
    """账号切换/停用后的安全退订结果。"""

    removed_sources: tuple[str, ...] = ()
    remaining: tuple[str, ...] = ()
    close_session: bool = False


@runtime_checkable
class SubscriptionDemandPort(Protocol):
    """订阅需求注册表的 kernel 端口（实现由 processes 注入）。"""

    async def update_source(
        self,
        account_id: int,
        source: str,
        contracts: Iterable[str],
        *,
        now: datetime | None = None,
    ) -> SubscriptionDelta: ...

    async def drop_source(
        self, account_id: int, source: str, *, now: datetime | None = None
    ) -> SubscriptionDelta: ...

    async def add_manual_view(
        self,
        account_id: int,
        contract: str,
        *,
        ttl_seconds: int | None = None,
        now: datetime | None = None,
    ) -> SubscriptionDelta: ...

    async def sweep_expired_manual_views(
        self, account_id: int, *, now: datetime | None = None
    ) -> SubscriptionDelta: ...

    async def plan(
        self, account_id: int, *, now: datetime | None = None
    ) -> SubscriptionPlan: ...

    async def acknowledge_unsubscribed(
        self, account_id: int, contracts: Iterable[str]
    ) -> None: ...

    async def want_contracts(self, account_id: int) -> dict[str, frozenset[str]]: ...

    async def retire_account(
        self, account_id: int, *, now: datetime | None = None
    ) -> AccountRetirement: ...

    async def clear(self, account_id: int) -> None: ...


__all__ = [
    "DEFAULT_MANUAL_VIEW_TTL_SECONDS",
    "DEFAULT_UNSUB_GRACE_SECONDS",
    "MANUAL_VIEW",
    "PENDING_ORDER",
    "PERSISTENT_SOURCES",
    "POSITION",
    "PROTECTIVE",
    "RETIRABLE_SOURCES",
    "SOURCES",
    "STRATEGY",
    "AccountRetirement",
    "SubscriptionDelta",
    "SubscriptionDemandPort",
    "SubscriptionPlan",
    "normalize_contract",
]
