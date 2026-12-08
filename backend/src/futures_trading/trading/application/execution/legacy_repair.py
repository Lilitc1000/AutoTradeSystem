"""历史重复订单行一次性修复（P0-4）。

背景：
- ``orders.signal_id`` 曾是 varchar(32)，而人工单生成 39 字符 → 提交投影
  INSERT 失败；FillWriter 只能按成交补记一条无 ``OrderRef/FrontID/SessionID``
  的 manual 行。
- 网关重启时柜台订单快照找不到这条无三字段的本地行，于是又生成
  ``ctp:{front}:{session}:{ref}`` 外部行；同一柜台订单在本地变成两行，
  manual 行始终缺 OrderRef，对账 ``order_diffs`` 永久非空。

修复原则（只标记/合并，不删除账本）：
1. 外部行与无 OrderRef 的本地行按 contract/direction/offset/quantity 关联，
   候选唯一时补三字段，并把外部行的成交迁移到本地行；
2. 候选不唯一时用时间差（created_at）收敛，仍不唯一则不猜测；
3. 无法关联的外部行标 ``reject_reason='legacy_duplicate'``，由
   ``compare_orders`` 排除，不再阻断活动委托对账；
4. 所有操作可重复执行（幂等）；``--dry-run`` 只输出候选，不写库。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from ...infrastructure.persistence.models import Order, Trade
from .order_projection import MISSING_SUBMIT_PROJECTION, refresh_order_fill
from .reconciliation import LEGACY_DUPLICATE_REASON

# 多个同业务键候选时，用时间差收敛：
# - 紧窗口内恰好一个候选 → 关联；
# - 否则最近候选 <= LEGACY_MAX_LINK_SECONDS 且比次近候选至少小
#   LEGACY_LINK_MARGIN_SECONDS（时间上明显可分）→ 关联；
# - 其余情况不猜，标记 legacy_duplicate。
# 唯一候选不受时间限制：提交投影失败到重启同步之间可能间隔数小时。
LEGACY_LINK_TIME_WINDOW_SECONDS = 600.0
LEGACY_MAX_LINK_SECONDS = 24 * 3600.0
LEGACY_LINK_MARGIN_SECONDS = 3600.0

# 订单状态推进优先级（与 order_projection 一致；只允许向更终态合并）。
_STATUS_RANK = {
    "PENDING": 0,
    "SUBMITTED": 1,
    "PARTIAL": 2,
    "CANCELLED": 3,
    "REJECTED": 3,
    "FILLED": 4,
}


@dataclass(frozen=True)
class LegacyDuplicateCandidate:
    """一条待修复/待标记的遗留重复订单。"""

    account_id: int | None
    manual_order_id: str | None
    external_order_id: str
    order_ref: str | None
    front_id: int | None
    session_id: int | None
    action: str  # link / skip / ambiguous
    trades_to_move: int
    time_delta_seconds: float | None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_external_key(
    order_id: str,
) -> tuple[int, int, str] | None:
    """解析 ``ctp:{front}:{session}:{ref}``。

    注意 SessionID 可能是负数（例如 -334493262），不能用只匹配正数的正则。
    """
    parts = str(order_id).split(":")
    if len(parts) != 4 or parts[0] != "ctp":
        return None
    try:
        return int(parts[1]), int(parts[2]), parts[3]
    except ValueError:
        return None


def _seconds_between(a: datetime | None, b: datetime | None) -> float | None:
    if a is None or b is None:
        return None
    if a.tzinfo is None:
        a = a.replace(tzinfo=UTC)
    if b.tzinfo is None:
        b = b.replace(tzinfo=UTC)
    return abs((a - b).total_seconds())


def _is_external(row: Order) -> bool:
    return bool(str(row.order_id).startswith("ctp:"))


def _business_key(row: Order) -> tuple[str, str, str, Decimal]:
    return (
        str(row.contract),
        str(row.direction),
        str(row.offset),
        Decimal(str(row.quantity)),
    )


def _needs_triple(row: Order) -> bool:
    """本地行缺完整三件套（OrderRef/FrontID/SessionID）。"""
    return not row.order_ref or row.front_id is None or row.session_id is None


def _needs_followup(manual: Order, external: Order) -> bool:
    """已关联的 manual 行是否仍需要按外部行（柜台权威）合并一次。"""
    if _needs_triple(manual):
        return True
    if manual.order_ref != external.order_ref:
        return True
    if Decimal(str(manual.quantity)) != Decimal(str(external.quantity)):
        return True
    if _STATUS_RANK.get(str(manual.status), 0) < _STATUS_RANK.get(
        str(external.status), 0
    ):
        return True
    if (
        external.limit_price is not None
        and Decimal(str(manual.limit_price or 0)) != Decimal(str(external.limit_price))
    ):
        return True
    return manual.reject_reason == MISSING_SUBMIT_PROJECTION


def _link_target(manual: Order, external: Order) -> bool:
    """manual 行是否可作为 external 行的合并目标。"""
    if _is_external(manual) or manual.reject_reason == LEGACY_DUPLICATE_REASON:
        return False
    if manual.account_id != external.account_id:
        return False
    if not _needs_triple(manual):
        # 已有完整三件套但 ref 不同：可能是另一笔柜台订单，不合并。
        return manual.order_ref == external.order_ref
    return _business_key(manual) == _business_key(external)


async def _count_trades(session: AsyncSession, order_pk: int) -> int:
    result = await session.execute(select(Trade.id).where(Trade.order_pk == order_pk))
    return len(result.scalars().all())


async def find_legacy_duplicates(
    session: AsyncSession, *, account_id: int | None = None
) -> list[LegacyDuplicateCandidate]:
    """扫描外部 ``ctp:*`` 订单行，输出可关联/需标记的候选列表。"""
    stmt = select(Order).where(Order.order_id.like("ctp:%")).order_by(Order.id)
    if account_id is not None:
        stmt = stmt.where(Order.account_id == account_id)
    externals = (await session.execute(stmt)).scalars().all()
    if not externals:
        return []

    local_stmt = select(Order).where(Order.order_id.not_like("ctp:%")).order_by(Order.id)
    if account_id is not None:
        local_stmt = local_stmt.where(Order.account_id == account_id)
    locals_ = (await session.execute(local_stmt)).scalars().all()

    candidates: list[LegacyDuplicateCandidate] = []
    for external in externals:
        parsed = parse_external_key(external.order_id)
        order_ref = str(external.order_ref or (parsed[2] if parsed else "") or "") or None
        front_id = external.front_id if external.front_id is not None else (parsed[0] if parsed else None)
        session_id = (
            external.session_id if external.session_id is not None else (parsed[1] if parsed else None)
        )
        business_matches = [row for row in locals_ if _link_target(row, external)]
        matches = business_matches
        # 同一业务键多笔候选时，用时间差收敛；无法唯一确定则不猜。
        if len(matches) > 1:
            timed_with_delta = [
                (row, _seconds_between(row.created_at, external.created_at))
                for row in matches
            ]
            timed: list[tuple[Order, float]] = [
                (row, delta) for row, delta in timed_with_delta if delta is not None
            ]
            timed.sort(key=lambda item: item[1] or 0.0)
            in_window = [
                (row, delta)
                for row, delta in timed
                if delta <= LEGACY_LINK_TIME_WINDOW_SECONDS
            ]
            if len(in_window) == 1:
                matches = [in_window[0][0]]
            elif len(timed) >= 2:
                best, best_delta = timed[0]
                second_delta = timed[1][1]
                if (
                    best_delta <= LEGACY_MAX_LINK_SECONDS
                    and second_delta - best_delta >= LEGACY_LINK_MARGIN_SECONDS
                ):
                    matches = [best]
                else:
                    matches = [row for row, _ in timed]
            else:
                matches = []
        trades_to_move = await _count_trades(session, int(external.id))
        if len(matches) == 1:
            target = matches[0]
            already_done = (
                external.reject_reason == LEGACY_DUPLICATE_REASON
                and not _needs_followup(target, external)
            )
            candidates.append(
                LegacyDuplicateCandidate(
                    account_id=external.account_id,
                    manual_order_id=target.order_id,
                    external_order_id=external.order_id,
                    order_ref=order_ref,
                    front_id=front_id,
                    session_id=session_id,
                    action="skip" if already_done else "link",
                    trades_to_move=trades_to_move,
                    time_delta_seconds=_seconds_between(
                        target.created_at, external.created_at
                    ),
                    reason="已修复（无需变更）" if already_done else None,
                )
            )
            continue
        if not matches and not business_matches:
            # 没有任何本地候选：正常的外部终端订单，不能误标 legacy_duplicate。
            candidates.append(
                LegacyDuplicateCandidate(
                    account_id=external.account_id,
                    manual_order_id=None,
                    external_order_id=external.order_id,
                    order_ref=order_ref,
                    front_id=front_id,
                    session_id=session_id,
                    action="skip",
                    trades_to_move=trades_to_move,
                    time_delta_seconds=None,
                    reason="无匹配的本地订单（正常外部订单，不标记）",
                )
            )
            continue
        candidates.append(
            LegacyDuplicateCandidate(
                account_id=external.account_id,
                manual_order_id=None,
                external_order_id=external.order_id,
                order_ref=order_ref,
                front_id=front_id,
                session_id=session_id,
                action="ambiguous",
                trades_to_move=trades_to_move,
                time_delta_seconds=None,
                reason=(
                    f"业务键匹配到 {len(business_matches)} 个本地订单，"
                    "时间窗口内无唯一候选（需人工核对）"
                ),
            )
        )
    return candidates


async def apply_legacy_repair(
    session: AsyncSession,
    candidates: list[LegacyDuplicateCandidate],
) -> dict[str, int]:
    """执行修复：补三字段 + 迁移成交 + 标记遗留外部行（不删除任何行）。"""
    stats = {"linked": 0, "marked": 0, "trades_moved": 0, "skipped": 0}
    for candidate in candidates:
        if candidate.action == "skip":
            stats["skipped"] += 1
            continue
        external = (
            await session.execute(
                select(Order)
                .where(Order.order_id == candidate.external_order_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if external is None:
            stats["skipped"] += 1
            continue
        manual = None
        if candidate.action == "link" and candidate.manual_order_id:
            manual = (
                await session.execute(
                    select(Order)
                    .where(Order.order_id == candidate.manual_order_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if (
                manual is None
                or not candidate.order_ref
                or candidate.front_id is None
                or candidate.session_id is None
            ):
                # 三字段不完整时无法完成关联：不标记外部行，留给人工核对。
                stats["skipped"] += 1
                continue
        if (
            manual is not None
            and candidate.order_ref
            and candidate.front_id is not None
            and candidate.session_id is not None
        ):
            # 补齐三字段（只补缺失，不覆盖已有值）
            manual.order_ref = manual.order_ref or candidate.order_ref
            manual.front_id = manual.front_id if manual.front_id is not None else candidate.front_id
            manual.session_id = (
                manual.session_id if manual.session_id is not None else candidate.session_id
            )
            # 合并委托量/委托价/状态（外部行是柜台快照，权威口径）。
            manual.quantity = Decimal(str(external.quantity))
            if external.limit_price is not None:
                manual.limit_price = Decimal(str(external.limit_price))
            if _STATUS_RANK.get(str(external.status), 0) >= _STATUS_RANK.get(
                str(manual.status), 0
            ):
                manual.status = str(external.status)
            # 提交投影失败标记已失效：三字段/委托量已由柜台快照补齐。
            if manual.reject_reason == MISSING_SUBMIT_PROJECTION:
                manual.reject_reason = None
            manual.updated_at = datetime.now(UTC)
            # 迁移外部行成交到 manual 行（账本行保留，不删除）
            moved = (
                cast(
                    CursorResult[Any],
                    await session.execute(
                        update(Trade)
                        .where(Trade.order_pk == external.id)
                        .values(order_pk=manual.id)
                    ),
                ).rowcount
                or 0
            )
            stats["trades_moved"] += int(moved)
            await refresh_order_fill(session, int(manual.id))
            stats["linked"] += 1
        # 标记外部重复行，让 compare_orders 排除；状态/成交/账本均保留。
        external.reject_reason = LEGACY_DUPLICATE_REASON
        external.updated_at = datetime.now(UTC)
        stats["marked"] += 1
    return stats


__all__ = [
    "LEGACY_LINK_MARGIN_SECONDS",
    "LEGACY_LINK_TIME_WINDOW_SECONDS",
    "LEGACY_MAX_LINK_SECONDS",
    "LegacyDuplicateCandidate",
    "apply_legacy_repair",
    "find_legacy_duplicates",
    "parse_external_key",
]
