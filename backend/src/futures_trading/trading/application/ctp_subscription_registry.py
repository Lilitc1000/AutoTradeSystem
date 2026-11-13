"""F80-C1 CTP 动态订阅需求注册表（application）。

职责：把 ``(account_id, contract)`` 的需求来源（持仓/策略实例/保护单/未完成
委托/手动查看）合并为引用集合，计算“应保持订阅”“可以退订”的合约，并把
宽限期从“引用归零”开始计时。

边界：
- 本模块只做引用计数与宽限判定，不连 CTP、不发控制消息、不写行情快照；
  Redis/DB 适配在 ``infrastructure/ctp/subscription_manager.py``。
- 持久来源（POSITION/STRATEGY/PROTECTIVE/PENDING_ORDER）由 md_gateway 周期
  从柜台快照/DB 重建；MANUAL_VIEW 是短租，不得成为持仓/保护单的替代来源。
- 采集失败不得表现为“来源为空”：调用方必须跳过本轮更新，否则退订会误伤
  持仓/保护单（INV-80-12）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Protocol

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


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


@dataclass(frozen=True)
class ContractDemand:
    """单个合约的引用集合与宽限计时。"""

    sources: frozenset[str] = frozenset()
    empty_since: datetime | None = None
    manual_view_until: datetime | None = None

    @property
    def active(self) -> bool:
        return bool(self.sources)

    def to_record(self) -> dict[str, Any]:
        return {
            "sources": sorted(self.sources),
            "empty_since": _iso(self.empty_since),
            "manual_view_until": _iso(self.manual_view_until),
        }

    @classmethod
    def from_record(cls, raw: Mapping[str, Any] | str | None) -> ContractDemand:
        if raw is None:
            return cls()
        if isinstance(raw, str):
            import json  # noqa: PLC0415 - 只为解析历史记录

            try:
                data: Mapping[str, Any] = json.loads(raw)
            except (TypeError, ValueError):
                return cls()
        else:
            data = raw
        sources = data.get("sources")
        valid = (
            frozenset(str(item) for item in sources if str(item) in SOURCES)
            if isinstance(sources, (list, tuple, set, frozenset))
            else frozenset()
        )
        return cls(
            sources=valid,
            empty_since=_parse_time(data.get("empty_since")),
            manual_view_until=_parse_time(data.get("manual_view_until")),
        )


class SubscriptionStore(Protocol):
    """需求注册表的持久化端口（Redis 实现见 infrastructure/ctp）。"""

    async def load(self, account_id: int) -> dict[str, Mapping[str, Any] | str]: ...

    async def save(self, account_id: int, records: Mapping[str, Mapping[str, Any] | str]) -> None: ...

    async def clear(self, account_id: int) -> None: ...


class InMemorySubscriptionStore:
    """测试/单进程使用的内存存储；不跨进程、不持久化。"""

    def __init__(self) -> None:
        self._data: dict[int, dict[str, dict[str, Any]]] = {}

    async def load(self, account_id: int) -> dict[str, Mapping[str, Any] | str]:
        return {contract: dict(record) for contract, record in self._data.get(account_id, {}).items()}

    async def save(self, account_id: int, records: Mapping[str, Mapping[str, Any] | str]) -> None:
        self._data[account_id] = {
            contract: dict(record) if isinstance(record, Mapping) else ContractDemand.from_record(record).to_record()
            for contract, record in records.items()
        }

    async def clear(self, account_id: int) -> None:
        self._data.pop(account_id, None)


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


class CtpSubscriptionRegistry:
    """``(account, contract)`` 引用计数 + 宽限退订判定（无 I/O 之外副作用）。"""

    def __init__(
        self,
        store: SubscriptionStore,
        *,
        grace_seconds: int = DEFAULT_UNSUB_GRACE_SECONDS,
        manual_view_ttl_seconds: int = DEFAULT_MANUAL_VIEW_TTL_SECONDS,
        now: Any = None,
    ) -> None:
        self._store = store
        self._grace_seconds = max(0, int(grace_seconds))
        self._manual_view_ttl_seconds = max(1, int(manual_view_ttl_seconds))
        self._now = now or datetime.now

    # ---- 读写辅助 ----

    def _clock(self, now: datetime | None) -> datetime:
        return now if now is not None else self._now()

    async def _load(self, account_id: int) -> dict[str, ContractDemand]:
        raw = await self._store.load(account_id)
        return {
            normalize_contract(contract): ContractDemand.from_record(record)
            for contract, record in raw.items()
            if normalize_contract(contract)
        }

    async def _save(self, account_id: int, demands: Mapping[str, ContractDemand]) -> None:
        await self._store.save(
            account_id,
            {contract: demand.to_record() for contract, demand in demands.items()},
        )

    @staticmethod
    def _sources_map(demands: Mapping[str, ContractDemand]) -> Mapping[str, frozenset[str]]:
        return MappingProxyType(
            {contract: demand.sources for contract, demand in demands.items() if demand.active}
        )

    @staticmethod
    def _validate_source(source: str) -> str:
        key = str(source).strip().upper()
        if key not in SOURCES:
            raise ValueError(f"未知订阅来源: {source!r}")
        return key

    # ---- 引用更新 ----

    async def update_source(
        self,
        account_id: int,
        source: str,
        contracts: Iterable[str],
        *,
        now: datetime | None = None,
    ) -> SubscriptionDelta:
        """用某来源的最新合约集合覆盖旧集合；其他来源保持不变。

        同一来源重复提交相同集合是幂等的：引用未发生“无→有”变化时不会
        再次进入 ``to_subscribe``。
        """
        key = self._validate_source(source)
        moment = self._clock(now)
        desired = {normalize_contract(item) for item in contracts if normalize_contract(item)}
        before = await self._load(account_id)
        after: dict[str, ContractDemand] = {}

        for contract, demand in before.items():
            sources = set(demand.sources)
            sources.discard(key)
            if contract in desired:
                sources.add(key)
            manual_until = demand.manual_view_until
            if key == MANUAL_VIEW and contract not in desired:
                manual_until = None
            if sources:
                after[contract] = ContractDemand(frozenset(sources), None, manual_until)
            else:
                after[contract] = ContractDemand(
                    frozenset(), demand.empty_since or moment, manual_until
                )

        for contract in desired:
            if contract in after:
                continue
            after[contract] = ContractDemand(
                frozenset({key}),
                None,
                moment + timedelta(seconds=self._manual_view_ttl_seconds) if key == MANUAL_VIEW else None,
            )

        to_subscribe = tuple(
            sorted(
                contract
                for contract, demand in after.items()
                if demand.active and not before.get(contract, ContractDemand()).active
            )
        )
        to_unsubscribe = tuple(sorted(self._expired(after, moment)))
        await self._save(account_id, after)
        return SubscriptionDelta(
            to_subscribe=to_subscribe,
            to_unsubscribe=to_unsubscribe,
            empty=not any(demand.active for demand in after.values()),
        )

    async def drop_source(
        self, account_id: int, source: str, *, now: datetime | None = None
    ) -> SubscriptionDelta:
        """移除某来源的全部引用（账号切换/停用、策略停止时使用）。"""
        return await self.update_source(account_id, source, (), now=now)

    async def add_manual_view(
        self,
        account_id: int,
        contract: str,
        *,
        ttl_seconds: int | None = None,
        now: datetime | None = None,
    ) -> SubscriptionDelta:
        """登记/续租手动查看（短租；不得替代持仓/保护单来源）。"""
        code = normalize_contract(contract)
        if not code:
            raise ValueError("MANUAL_VIEW 必须提供合约")
        moment = self._clock(now)
        ttl = self._manual_view_ttl_seconds if ttl_seconds is None else max(1, int(ttl_seconds))
        before = await self._load(account_id)
        demand = before.get(code, ContractDemand())
        sources = set(demand.sources)
        sources.add(MANUAL_VIEW)
        after = dict(before)
        after[code] = ContractDemand(
            frozenset(sources), None, moment + timedelta(seconds=ttl)
        )
        to_subscribe = (code,) if not demand.active else ()
        await self._save(account_id, after)
        to_unsubscribe = tuple(sorted(self._expired(after, moment)))
        return SubscriptionDelta(
            to_subscribe=to_subscribe,
            to_unsubscribe=to_unsubscribe,
            empty=not any(item.active for item in after.values()),
        )

    async def sweep_expired_manual_views(
        self, account_id: int, *, now: datetime | None = None
    ) -> SubscriptionDelta:
        """清理已过期的手动查看租约；引用归零的合约进入宽限计时。"""
        moment = self._clock(now)
        before = await self._load(account_id)
        after: dict[str, ContractDemand] = {}
        changed = False
        for contract, demand in before.items():
            if MANUAL_VIEW not in demand.sources:
                after[contract] = demand
                continue
            until = demand.manual_view_until
            if until is not None and until > moment:
                after[contract] = demand
                continue
            sources = set(demand.sources)
            sources.discard(MANUAL_VIEW)
            changed = True
            after[contract] = (
                ContractDemand(frozenset(sources), None, None)
                if sources
                else ContractDemand(frozenset(), demand.empty_since or until or moment, None)
            )
        if changed:
            await self._save(account_id, after)
        to_unsubscribe = tuple(sorted(self._expired(after, moment)))
        return SubscriptionDelta(
            to_subscribe=(),
            to_unsubscribe=to_unsubscribe,
            empty=not any(demand.active for demand in after.values()),
        )

    # ---- 计划与退订 ----

    def _expired(self, demands: Mapping[str, ContractDemand], now: datetime) -> set[str]:
        """引用归零且宽限到期的合约（只有这里才允许真正退订）。"""
        grace = timedelta(seconds=self._grace_seconds)
        return {
            contract
            for contract, demand in demands.items()
            if not demand.active
            and demand.empty_since is not None
            and now - demand.empty_since >= grace
        }

    async def plan(self, account_id: int, *, now: datetime | None = None) -> SubscriptionPlan:
        """计算当前应保持的订阅集合与可退订合约（纯查询 + 过期租约清理）。"""
        moment = self._clock(now)
        await self.sweep_expired_manual_views(account_id, now=moment)
        demands = await self._load(account_id)
        expired = self._expired(demands, moment)
        active = tuple(sorted(contract for contract, demand in demands.items() if demand.active))
        # 宽限中的合约（引用已归零但未到期）仍保持订阅，等待可能重新出现的引用；
        # 它们不计入 active，也不进入本轮退订集合。
        contracts = tuple(
            sorted(contract for contract in demands if contract not in expired)
        )
        to_unsubscribe = tuple(sorted(expired))
        return SubscriptionPlan(
            account_id=account_id,
            contracts=contracts,
            active=active,
            sources=self._sources_map(demands),
            to_subscribe=(),
            to_unsubscribe=to_unsubscribe,
            empty=not active,
        )

    async def acknowledge_unsubscribed(
        self, account_id: int, contracts: Iterable[str]
    ) -> None:
        """退订成功后删除对应条目，避免下一轮重复发送退订请求。

        若宽限内引用已经恢复，则保留条目（不能把恢复的需求删掉）。
        """
        targets = {normalize_contract(item) for item in contracts if normalize_contract(item)}
        if not targets:
            return
        demands = await self._load(account_id)
        kept = {
            contract: demand
            for contract, demand in demands.items()
            if contract not in targets or demand.active
        }
        if kept:
            await self._save(account_id, kept)
        else:
            await self._store.clear(account_id)

    async def want_contracts(self, account_id: int) -> dict[str, frozenset[str]]:
        """当前引用集合（调试/验收；只返回仍有引用的合约）。"""
        demands = await self._load(account_id)
        return {
            contract: demand.sources for contract, demand in demands.items() if demand.active
        }

    # ---- 账号切换/停用 ----

    async def retire_account(
        self, account_id: int, *, now: datetime | None = None
    ) -> AccountRetirement:
        """安全移除账号可失效来源；持仓/保护单/未完成委托硬保留。

        单账号 md_gateway 无法同时服务两个账号，切换时必须把旧账号的
        策略/手动查看来源移除，但不得先退订仍有持仓/ARMED 保护单的合约
        （引用非空即不会进入退订；是否关闭会话由调用方按 ``remaining`` 决定）。
        """
        removed: list[str] = []
        for source in sorted(RETIRABLE_SOURCES):
            demands = await self._load(account_id)
            if not any(source in demand.sources for demand in demands.values()):
                continue
            await self.drop_source(account_id, source, now=now)
            removed.append(source)
        demands = await self._load(account_id)
        remaining = tuple(sorted(contract for contract, demand in demands.items() if demand.active))
        return AccountRetirement(
            removed_sources=tuple(removed),
            remaining=remaining,
            close_session=not remaining,
        )

    async def clear(self, account_id: int) -> None:
        """账号停用且所有来源为空时清空注册表（快照由 TTL 自然过期）。"""
        await self._store.clear(account_id)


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
    "normalize_contract",
]
