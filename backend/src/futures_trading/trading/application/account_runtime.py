"""账号运行态判定（W-MA-A）：active 与 retained 的唯一来源。

``retained`` 是派生状态（不落库）：账号虽已不是 active，但仍有持仓/保护单/
待执行减仓意图/未完成委托，交易与行情会话必须保留，保证减仓、保护、撤单、
对账等降风险动作在线。active 账号永远视为 retained（会话不得因切换被关闭）。

判定口径（docs/features/live-multi-account-execution-design.md §5）：

- POSITION：柜台持仓快照 ∪ 本地 ``positions``（经实例绑定账号）；
- PROTECTIVE：``protective_orders`` 的 ARMED/TRIGGERED/EXECUTING；
- PENDING：``strategy_pending_signals`` 的 PENDING/EXECUTING 且实例未 STOPPED；
- OPEN_ORDERS：``orders`` 未终态。

任一来源查询异常时该类按“可能有”处理（retained=true），并记录
``unavailable_sources``；禁止把查询失败当成“无敞口”关闭会话（INV-MA-5）。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select

from ...common.types import ZERO
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    Order,
    Position,
    ProtectiveOrder,
    StrategyInstance,
    StrategyPendingSignal,
    TradeAccount,
    WebUser,
)
from .broker_snapshot import read_broker_position_snapshot, snapshot_is_fresh
from .pending_signal_service import ACTIVE_PENDING_STATUSES, ONLINE_INSTANCE_STATUSES

logger = logging.getLogger(__name__)

# retained 原因枚举（API/日志/审计共用，禁止各调用方自定义字符串）。
RETAINED_POSITION = "POSITION"
RETAINED_PROTECTIVE = "PROTECTIVE"
RETAINED_PENDING = "PENDING"
RETAINED_OPEN_ORDERS = "OPEN_ORDERS"
RETAINED_ACTIVE = "ACTIVE"
# 判定查询失败时记录的来源（不影响 retained 判定，仅供排障）。
SOURCE_ACCOUNTS = "ACCOUNTS"
SOURCE_POSITION = "POSITION"
SOURCE_PROTECTIVE = "PROTECTIVE"
SOURCE_PENDING = "PENDING"
SOURCE_OPEN_ORDERS = "OPEN_ORDERS"

_PROTECTIVE_ACTIVE_STATUSES = ("ARMED", "TRIGGERED", "EXECUTING")
_OPEN_ORDER_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL")
# 判定来源异常日志限频（每个来源 300s 一条）。
_WARN_INTERVAL_SECONDS = 300.0


@dataclass(frozen=True)
class AccountRuntimeSnapshot:
    """一次运行态判定结果（秒级快照，不落库）。"""

    active_ids: tuple[int, ...] = ()
    # active ∪ 有敞口的非 active；会话必须保留的账号集合。
    retained_ids: tuple[int, ...] = ()
    reasons: dict[int, tuple[str, ...]] = field(default_factory=dict)
    unavailable_sources: tuple[str, ...] = ()
    # 账号清单查询是否成功；失败时调用方不得据此关闭现有会话。
    accounts_available: bool = True
    # 账号表当前存在的全部 id；会话 id 不在其中 = 账号已删除（立即硬关闭）。
    known_ids: tuple[int, ...] = ()
    # owner 已禁用的账号；不得作为 active/retained，会话必须立即关闭。
    disabled_ids: tuple[int, ...] = ()

    def is_active(self, account_id: int) -> bool:
        return int(account_id) in self.active_ids

    def is_retained(self, account_id: int) -> bool:
        return int(account_id) in self.retained_ids

    def reasons_for(self, account_id: int) -> tuple[str, ...]:
        return self.reasons.get(int(account_id), ())


@dataclass(frozen=True)
class _AccountRow:
    id: int
    owner_id: int | None
    is_active: bool
    owner_status: str | None


async def _load_account_rows() -> list[_AccountRow]:
    """读取全部交易账号 + owner 状态（禁用 owner 的账号不构成 retained）。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    TradeAccount.id,
                    TradeAccount.owner_id,
                    TradeAccount.is_active,
                    WebUser.status,
                ).outerjoin(WebUser, WebUser.id == TradeAccount.owner_id)
            )
        ).all()
    return [
        _AccountRow(
            id=int(row[0]),
            owner_id=int(row[1]) if row[1] is not None else None,
            is_active=bool(row[2]),
            owner_status=str(row[3]) if row[3] is not None else None,
        )
        for row in rows
    ]


async def _load_broker_position_ids(account_ids: set[int]) -> tuple[set[int], bool]:
    """柜台持仓快照命中的账号；无快照账号视为未知（返回 available=False）。"""
    rows_by_account, checked_at, ok, _available, error = (
        await read_broker_position_snapshot(sorted(account_ids))
    )
    # ok=false / 过期快照不能证明“无持仓”，按未知处理（fail-safe 保留会话）。
    if error is not None or not ok or not snapshot_is_fresh(checked_at):
        return set(), False
    hit: set[int] = set()
    for account_id, rows in rows_by_account.items():
        for row in rows:
            try:
                quantity = Decimal(str(row.get("Position", "0") or "0"))
            except (InvalidOperation, ValueError):
                # 行数据非法时整批不可信，不能少计后当成“无持仓”。
                return set(), False
            if quantity > ZERO:
                hit.add(int(account_id))
    # 任一账号没有快照都无法证明“无持仓”，按未知处理（fail-safe）。
    missing = set(account_ids) - set(rows_by_account)
    return hit, not missing


async def _load_local_position_ids(account_ids: set[int]) -> set[int]:
    """本地持仓投影（positions 经实例绑定账号）；仅作柜台快照的宁多勿漏补充。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(StrategyInstance.account_id)
                .join(Position, Position.instance_id == StrategyInstance.instance_id)
                .where(
                    StrategyInstance.account_id.in_(sorted(account_ids)),
                    Position.quantity > ZERO,
                )
                .distinct()
            )
        ).scalars().all()
    return {int(value) for value in rows if value is not None}


async def _load_protective_ids(account_ids: set[int]) -> set[int]:
    async with database.session() as session:
        rows = (
            await session.execute(
                select(ProtectiveOrder.account_id)
                .where(
                    ProtectiveOrder.account_id.in_(sorted(account_ids)),
                    ProtectiveOrder.status.in_(_PROTECTIVE_ACTIVE_STATUSES),
                )
                .distinct()
            )
        ).scalars().all()
    return {int(value) for value in rows if value is not None}


async def _load_pending_ids(account_ids: set[int]) -> set[int]:
    """待执行减仓信号（实例在线）。

    W-MA-A/B 裁决：切换时旧账号 OPEN/UNKNOWN PENDING 一律取消，只有
    ``intent_hint=CLOSE`` 需要 retained 通道继续执行；因此这里只算减仓意图。
    STOPPED 实例的 PENDING 由巡检取消，不算 retained。
    """
    async with database.session() as session:
        rows = (
            await session.execute(
                select(StrategyPendingSignal.account_id)
                .join(
                    StrategyInstance,
                    StrategyInstance.instance_id == StrategyPendingSignal.instance_id,
                )
                .where(
                    StrategyPendingSignal.account_id.in_(sorted(account_ids)),
                    StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES),
                    func.upper(
                        func.trim(
                            func.coalesce(StrategyPendingSignal.intent_hint, "")
                        )
                    )
                    == "CLOSE",
                    StrategyInstance.status.in_(ONLINE_INSTANCE_STATUSES),
                )
                .distinct()
            )
        ).scalars().all()
    return {int(value) for value in rows if value is not None}


async def _load_open_order_ids(account_ids: set[int]) -> set[int]:
    async with database.session() as session:
        rows = (
            await session.execute(
                select(Order.account_id)
                .where(
                    Order.account_id.in_(sorted(account_ids)),
                    Order.status.in_(_OPEN_ORDER_STATUSES),
                )
                .distinct()
            )
        ).scalars().all()
    return {int(value) for value in rows if value is not None}


class AccountRuntimeRegistry:
    """判定 active/retained 集合（trade_gateway / md_gateway / API 共用）。

    ``cache_ttl`` 只用于 API 等高频只读调用；网关按自身同步周期调用时传 0，
    避免缓存掩盖刚发生的切换。查询失败不返回空集合冒充“无敞口”，而是把
    失败来源记入 ``unavailable_sources`` 并按不可能为空处理。
    """

    def __init__(self, *, cache_ttl: float = 0.0) -> None:
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._cached: AccountRuntimeSnapshot | None = None
        self._cached_at = 0.0
        self._warn_at: dict[str, float] = {}

    async def snapshot(
        self,
        *,
        force: bool = False,
        assume_inactive: set[int] | None = None,
    ) -> AccountRuntimeSnapshot:
        """计算当前运行态；``force=True`` 跳过缓存（切换后必须实时判定）。

        ``assume_inactive`` 用于切换预检：把“切换后将失去 active”的账号按
        非 active 重新判定 retained，结果不写入缓存。
        """
        now = time.monotonic()
        if (
            assume_inactive is None
            and not force
            and self._cached is not None
            and now - self._cached_at < self._cache_ttl
        ):
            return self._cached
        snapshot = await self._build_snapshot(assume_inactive)
        if assume_inactive is None:
            self._cached = snapshot
            self._cached_at = now
        return snapshot

    async def _build_snapshot(
        self, assume_inactive: set[int] | None = None
    ) -> AccountRuntimeSnapshot:
        assumed = {int(value) for value in (assume_inactive or ())}
        try:
            rows = await _load_account_rows()
        except Exception as exc:  # noqa: BLE001 - 账号清单失败不得关闭现有会话
            self._warn_throttled(SOURCE_ACCOUNTS, exc)
            return AccountRuntimeSnapshot(
                unavailable_sources=(SOURCE_ACCOUNTS,),
                accounts_available=False,
            )

        disabled_ids = {
            row.id
            for row in rows
            if str(row.owner_status or "").lower() == "disabled"
        }
        active_ids = {
            row.id
            for row in rows
            if row.is_active and row.id not in assumed and row.id not in disabled_ids
        }
        # active 账号永远 retained（任务裁决：会话不得因切换关闭）。
        retained_ids: set[int] = set(active_ids)
        reasons: dict[int, list[str]] = {
            account_id: [RETAINED_ACTIVE] for account_id in active_ids
        }
        unavailable: list[str] = []

        candidates = {
            row.id
            for row in rows
            if row.id not in active_ids
            and str(row.owner_status or "").lower() != "disabled"
        }
        if candidates:
            position_ids, position_known = await self._load_or_unavailable(
                SOURCE_POSITION,
                _load_broker_position_ids,
                candidates,
                unavailable,
            )
            local_position_ids = await self._load_or_unavailable(
                SOURCE_POSITION,
                _load_local_position_ids,
                candidates,
                unavailable,
                default=set(),
            )
            protective_ids = await self._load_or_unavailable(
                SOURCE_PROTECTIVE,
                _load_protective_ids,
                candidates,
                unavailable,
                default=set(),
            )
            pending_ids = await self._load_or_unavailable(
                SOURCE_PENDING,
                _load_pending_ids,
                candidates,
                unavailable,
                default=set(),
            )
            order_ids = await self._load_or_unavailable(
                SOURCE_OPEN_ORDERS,
                _load_open_order_ids,
                candidates,
                unavailable,
                default=set(),
            )
            # 柜台快照缺失或任一 POSITION 来源失败，都不能证明“无持仓”。
            position_unknown = not bool(position_known) or SOURCE_POSITION in unavailable
            failed_sources = set(unavailable)
            for account_id in candidates:
                account_reasons: list[str] = []
                if position_unknown or account_id in position_ids or account_id in local_position_ids:
                    account_reasons.append(RETAINED_POSITION)
                # INV-MA-5：来源查询失败按该类“可能有”处理，不能当成“无敞口”。
                if SOURCE_PROTECTIVE in failed_sources or account_id in protective_ids:
                    account_reasons.append(RETAINED_PROTECTIVE)
                if SOURCE_PENDING in failed_sources or account_id in pending_ids:
                    account_reasons.append(RETAINED_PENDING)
                if SOURCE_OPEN_ORDERS in failed_sources or account_id in order_ids:
                    account_reasons.append(RETAINED_OPEN_ORDERS)
                if account_reasons:
                    retained_ids.add(account_id)
                    reasons[account_id] = account_reasons

        return AccountRuntimeSnapshot(
            active_ids=tuple(sorted(active_ids)),
            retained_ids=tuple(sorted(retained_ids)),
            reasons={key: tuple(value) for key, value in reasons.items()},
            unavailable_sources=tuple(sorted(set(unavailable))),
            accounts_available=True,
            known_ids=tuple(sorted(row.id for row in rows)),
            disabled_ids=tuple(sorted(disabled_ids)),
        )

    async def _load_or_unavailable(
        self,
        source: str,
        loader: Any,
        account_ids: set[int],
        unavailable: list[str],
        *,
        default: Any = None,
    ) -> Any:
        """执行单项来源查询；异常记入 unavailable 并按“可能有”返回。

        POSITION 使用 ``default=None`` 表示“未知”；其余来源返回空集合，
        但来源失败已在 ``unavailable`` 中标记，调用方必须保守保留账号。
        """
        try:
            return await loader(account_ids)
        except Exception as exc:  # noqa: BLE001 - 判定失败必须 fail-safe 保留
            self._warn_throttled(source, exc)
            unavailable.append(source)
            return default

    def _warn_throttled(self, source: str, exc: Exception) -> None:
        now = time.monotonic()
        last = self._warn_at.get(source, 0.0)
        if now - last < _WARN_INTERVAL_SECONDS:
            return
        self._warn_at[source] = now
        logger.warning("账号运行态判定来源 %s 查询失败（按 retained 保守处理）：%s", source, exc)


__all__ = [
    "AccountRuntimeRegistry",
    "AccountRuntimeSnapshot",
    "RETAINED_ACTIVE",
    "RETAINED_OPEN_ORDERS",
    "RETAINED_PENDING",
    "RETAINED_POSITION",
    "RETAINED_PROTECTIVE",
    "SOURCE_ACCOUNTS",
    "SOURCE_OPEN_ORDERS",
    "SOURCE_PENDING",
    "SOURCE_POSITION",
    "SOURCE_PROTECTIVE",
]
