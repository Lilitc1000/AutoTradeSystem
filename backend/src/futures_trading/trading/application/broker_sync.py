"""柜台快照 → 本地账本修复（W1-08 重启同步；W2-11 复用入口）。

职责：
- 把 CTP ``ReqQryOrder`` 快照应用到订单投影（不是只 append 内存）；
- 把 ``ReqQryTrade`` 快照按 ``trade_id`` 幂等 upsert 到 PG，并重算订单累计量/状态；
- 持仓快照不落库（本地持仓由 trades 推导），由调用方用于重新对账。

边界：
- 只落 PG，**不发布** ``trade.fill``——补拉成交若重发会让策略侧重复加仓；
  策略恢复/幂等属 W2-02。
- 外部终端（非本系统）产生的订单/成交没有本地 ``order_id``，按柜台三件套
  生成稳定键 ``ctp:{front_id}:{session_id}:{order_ref}``（成交无会话字段时
  退回 ``ctp:trade:{order_ref}``），重复同步不会新增行。
- 不改 W1-A 的成交契约：``trades.quantity`` 仍是本笔成交量。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select, update

from ..infrastructure.ctp.mapping import ctp_to_order_status, reject_reason_from_ctp
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import AuditLog, Order, ProtectiveOrder, Trade
from .order_projection import insert_trade_if_new, refresh_order_fill, upsert_order
from .protective_order_service import (
    protective_closed_quantity,
    upsert_bracket_from_fill,
)
from .reconciliation import LEGACY_DUPLICATE_REASON

logger = logging.getLogger(__name__)

_OFFSET_MAP = {
    "0": "OPEN",
    "1": "CLOSE",
    "3": "CLOSE_TODAY",
    "4": "CLOSE_YESTERDAY",
}

# P0-4：无 OrderRef 的本地订单（提交投影失败/旧数据）按业务键关联柜台快照时，
# 报单时间允许的偏差窗口。B6：快照必须带 InsertTime/TradingDay 才能做时间
# 校验；没有时间字段时不得按唯一业务键猜测（7x24 仿真曾把新外部单误绑到
# 多日前的历史 FILLED 订单上）。
ORDER_LINK_TIME_WINDOW_SECONDS = 600.0
_BEIJING = ZoneInfo("Asia/Shanghai")
_ACTIVE_ORDER_STATUSES = frozenset({"PENDING", "SUBMITTED", "PARTIAL"})


def _dec(value: object) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return Decimal("0")


def _int(value: object) -> int:
    try:
        return int(str(value or 0))
    except (TypeError, ValueError):
        return 0


def _direction(value: object) -> str:
    return "LONG" if str(value or "0") == "0" else "SHORT"


def _offset(value: object) -> str:
    return _OFFSET_MAP.get(str(value or "0"), "CLOSE")


def _symbol(contract: str) -> str:
    return "".join(ch for ch in contract if not ch.isdigit())


def _parse_trade_ts(trade_date: object, trade_time: object) -> datetime:
    """CTP TradeDate + TradeTime（北京时间）→ UTC aware datetime。

    与 FillWriter 的解析规则一致：有 TradeDate 用成交日期组合，避免跨零点
    补成“收到当天”；解析失败回退 now（不阻塞补拉）。
    """
    beijing = _BEIJING
    day_text = str(trade_date or "").strip()
    time_text = str(trade_time or "").strip()
    day: Any
    try:
        day = datetime.strptime(day_text, "%Y%m%d").date() if day_text else datetime.now(beijing).date()
    except ValueError:
        day = datetime.now(beijing).date()
    try:
        parsed = datetime.strptime(time_text, "%H:%M:%S").time()
    except ValueError:
        return datetime.now(UTC)
    return datetime.combine(day, parsed, tzinfo=beijing).astimezone(UTC)


def _order_status(raw: Mapping[str, Any]) -> str:
    # B7：柜台 ReqQryOrder 快照是权威当前状态；SimNow 7x24 撤单终态为
    # OrderStatus=5 & OrderSubmitStatus=3，必须落 CANCELLED。实时回报仍走
    # 保守映射（pending_cancel 才认 5），避免把正常过渡误判为撤单。
    return str(
        ctp_to_order_status(
            str(raw.get("OrderStatus", "")),
            str(raw.get("OrderSubmitStatus", "0")),
            authoritative=True,
        )
    )


def cancelled_snapshot_keys(snapshot: Mapping[str, Any]) -> set[tuple[int, int, str]]:
    """柜台快照中明确撤单终态（OrderStatus=5 & OrderSubmitStatus=3）的三件套。"""
    keys: set[tuple[int, int, str]] = set()
    for raw in snapshot.get("orders") or []:
        if str(raw.get("OrderStatus", "")).strip() != "5":
            continue
        if str(raw.get("OrderSubmitStatus", "0")).strip() != "3":
            continue
        order_ref = str(raw.get("OrderRef") or "").strip()
        front_id = _int(raw.get("FrontID"))
        session_id = _int(raw.get("SessionID"))
        if order_ref and front_id and session_id:
            keys.add((front_id, session_id, order_ref))
    return keys


async def apply_cancelled_orders_from_snapshot(
    session: Any,
    snapshot: Mapping[str, Any],
    *,
    account_id: int,
    actor: str = "trade_gateway",
) -> list[str]:
    """把柜台撤单终态快照应用到本地活动订单（B7，幂等、不删账本）。

    - 只处理本地 PENDING/SUBMITTED/PARTIAL 且三件套**精确匹配**柜台
      ``OrderStatus=5 & OrderSubmitStatus=3`` 的订单；
    - 置 ``status=CANCELLED``，保留委托量/成交量/三件套，不删除任何行；
    - 每笔实际变更追加 audit_log；重复调用不会重复写审计。
    """
    keys = cancelled_snapshot_keys(snapshot)
    if not keys:
        return []
    rows = list(
        (
            await session.execute(
                select(Order).where(
                    Order.account_id == account_id,
                    Order.status.in_(tuple(_ACTIVE_ORDER_STATUSES)),
                    Order.order_ref.is_not(None),
                    Order.front_id.is_not(None),
                    Order.session_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    changed: list[str] = []
    for row in rows:
        if row.reject_reason == LEGACY_DUPLICATE_REASON:
            continue
        key = (int(row.front_id or 0), int(row.session_id or 0), str(row.order_ref))
        if key not in keys:
            continue
        before = str(row.status)
        updated = (
            await session.execute(
                update(Order)
                .where(
                    Order.id == row.id,
                    Order.status.in_(tuple(_ACTIVE_ORDER_STATUSES)),
                )
                .values(status="CANCELLED", updated_at=datetime.now(UTC))
                .returning(Order.id)
            )
        ).scalar_one_or_none()
        if updated is None:
            # 并发已把订单推进到终态：不改、不写审计。
            continue
        session.add(
            AuditLog(
                action="order.cancelled_from_broker_snapshot",
                actor=actor,
                detail={
                    "order_id": row.order_id,
                    "account_id": account_id,
                    "contract": row.contract,
                    "order_ref": row.order_ref,
                    "front_id": row.front_id,
                    "session_id": row.session_id,
                    "before_status": before,
                    "after_status": "CANCELLED",
                    "broker_status": "5",
                    "broker_submit_status": "3",
                },
            )
        )
        changed.append(str(row.order_id))
    if changed:
        await session.flush()
        logger.info(
            "柜台撤单终态已应用 account=%s：%d 笔本地活动订单置 CANCELLED（%s）",
            account_id,
            len(changed),
            ", ".join(changed),
        )
    return changed


def _insert_time_candidates(
    raw: Mapping[str, Any], local_created_at: datetime | None = None
) -> tuple[datetime, ...]:
    """订单快照报单时间候选（UTC aware）。

    CTP ``TradingDay`` 在 7x24 仿真中可能是虚拟交易日（与 InsertTime 所在
    自然日相差一天甚至更多），因此除 TradingDay 外还尝试“当前北京时间日期”
    与“本地订单创建日期”。只用于时间窗校验，不改变落库字段。
    """
    text = str(raw.get("InsertTime") or raw.get("OrderInsertTime") or "").strip()
    if not text:
        return ()
    try:
        parsed_time = datetime.strptime(text, "%H:%M:%S").time()
    except ValueError:
        return ()

    days: list[Any] = []
    day_text = str(raw.get("TradingDay") or raw.get("TradeDate") or "").strip()
    if day_text:
        with contextlib.suppress(ValueError):
            days.append(datetime.strptime(day_text, "%Y%m%d").date())
    days.append(datetime.now(_BEIJING).date())
    if local_created_at is not None:
        if local_created_at.tzinfo is None:
            local_created_at = local_created_at.replace(tzinfo=UTC)
        days.append(local_created_at.astimezone(_BEIJING).date())

    seen: set[Any] = set()
    candidates: list[datetime] = []
    for day in days:
        if day in seen:
            continue
        seen.add(day)
        candidates.append(
            datetime.combine(day, parsed_time, tzinfo=_BEIJING).astimezone(UTC)
        )
    return tuple(candidates)


def _ctp_insert_time(raw: Mapping[str, Any]) -> datetime | None:
    """订单快照报单时间（InsertTime + TradingDay）→ UTC aware；缺失返回 None。"""
    candidates = _insert_time_candidates(raw)
    return candidates[0] if candidates else None


def _time_matches(raw: Mapping[str, Any], local_created_at: datetime | None) -> bool:
    """报单时间是否可验证且落在允许窗口内。

    B6：不再“快照无时间字段就 return True”；无 InsertTime 或本地无
    created_at 时视为不可验证，直接拒绝按业务键回填。
    """
    if local_created_at is None:
        return False
    if local_created_at.tzinfo is None:
        local_created_at = local_created_at.replace(tzinfo=UTC)
    for insert_time in _insert_time_candidates(raw, local_created_at):
        if (
            abs((insert_time - local_created_at).total_seconds())
            <= ORDER_LINK_TIME_WINDOW_SECONDS
        ):
            return True
    return False


def _business_key(raw: Mapping[str, Any]) -> tuple[str, str, str, Decimal]:
    """订单快照的业务键：(contract, direction, offset, 委托量)。"""
    return (
        str(raw.get("InstrumentID") or ""),
        _direction(raw.get("Direction")),
        _offset(raw.get("CombOffsetFlag")),
        _dec(raw.get("VolumeTotalOriginal")),
    )


def _external_order_id(front_id: int, session_id: int, order_ref: str) -> str:
    return f"ctp:{front_id}:{session_id}:{order_ref}"


def _order_record(
    raw: Mapping[str, Any],
    *,
    order_id: str,
    account_id: int,
) -> dict[str, Any] | None:
    """CTP 订单快照 → 订单投影记录；数量非法时返回 None。

    P0-3/P0-4：``quantity`` 只取柜台委托量 ``VolumeTotalOriginal``，
    绝不用 ``VolumeTraded`` 撑大；委托量非法（<=0）时交给成交兜底路径。
    """
    contract = str(raw.get("InstrumentID") or "")
    ref = str(raw.get("OrderRef") or "").strip()
    quantity = _dec(raw.get("VolumeTotalOriginal"))
    filled = _dec(raw.get("VolumeTraded"))
    if quantity <= 0:
        return None
    status = _order_status(raw)
    return {
        "order_id": order_id,
        "idempotency_key": f"ctp:{order_id}",
        "account_id": account_id,
        "instance_id": "manual",
        "contract": contract,
        "symbol": _symbol(contract),
        "direction": _direction(raw.get("Direction")),
        "offset": _offset(raw.get("CombOffsetFlag")),
        "quantity": quantity,
        "price_type": "LIMIT",
        "limit_price": _dec(raw.get("LimitPrice")) or None,
        "status": status,
        "filled_quantity": filled,
        "avg_fill_price": None,
        "reject_reason": (
            reject_reason_from_ctp(raw) if status == "REJECTED" else None
        ),
        "order_ref": ref or None,
        "front_id": _int(raw.get("FrontID")) or None,
        "session_id": _int(raw.get("SessionID")) or None,
        # P2-05：柜台报单时间/交易日原样保存（HH:MM:SS / YYYYMMDD），
        # 不做日期拼接或时区转换；缺失保持 NULL。
        "broker_insert_time": str(
            raw.get("InsertTime") or raw.get("OrderInsertTime") or ""
        ).strip() or None,
        "broker_trading_day": str(raw.get("TradingDay") or "").strip() or None,
    }


def _external_trade_order_record(
    raw: Mapping[str, Any],
    *,
    order_id: str,
    account_id: int,
    order_quantity: Decimal,
) -> dict[str, Any] | None:
    """仅根据成交快照构造外部订单（订单快照缺失时兜底）。

    这是**占位订单**：委托量未知，数量只能用成交累计量做最小正数占位，
    并以 PARTIAL + reject_reason 显式标记；filled_quantity 置 0，真实成交量
    由随后插入的 trades 聚合，避免把单笔 Volume 当订单累计量（P1-5）。
    """
    contract = str(raw.get("InstrumentID") or "")
    quantity = max(order_quantity, _dec(raw.get("Volume")))
    if quantity <= 0:
        return None
    return {
        "order_id": order_id,
        "idempotency_key": f"ctp:{order_id}",
        "account_id": account_id,
        "instance_id": "manual",
        "contract": contract,
        "symbol": _symbol(contract),
        "direction": _direction(raw.get("Direction")),
        "offset": _offset(raw.get("OffsetFlag")),
        "quantity": quantity,
        "price_type": "LIMIT",
        "limit_price": _dec(raw.get("Price")) or None,
        "status": "PARTIAL",
        "filled_quantity": Decimal("0"),
        "avg_fill_price": None,
        "reject_reason": "订单快照缺失：委托量未知（成交补拉）",
        "order_ref": str(raw.get("OrderRef") or "") or None,
        "front_id": None,
        "session_id": None,
        # P2-05：成交快照只有 TradeDate（柜台成交日期），没有报单时间；
        # broker_insert_time 保持 NULL，交易日原样落 TradeDate。
        "broker_insert_time": None,
        "broker_trading_day": str(raw.get("TradeDate") or "").strip() or None,
    }


def _match_unbound_no_ref(
    raw: Mapping[str, Any],
    *,
    unbound_no_ref: dict[tuple[str, str, str, Decimal], list[tuple[str, datetime | None]]],
) -> tuple[str | None, bool]:
    """业务键唯一匹配“完全没有 OrderRef”的本地订单（P0-4）。

    返回 (order_id, ambiguous)。ambiguous=True 表示存在多个候选，不该猜，
    也不该生成外部重复行；False + order_id=None 表示无候选或时间不匹配。
    """
    candidates = unbound_no_ref.get(_business_key(raw), [])
    if not candidates:
        return None, False
    # B6：业务键回填必须能验证报单时间。快照缺 InsertTime/TradingDay 时
    # 不得因为业务键唯一就直接关联——历史 FILLED 订单会被新外部单占用。
    has_insert_time = bool(
        str(raw.get("InsertTime") or raw.get("OrderInsertTime") or "").strip()
    )
    if not has_insert_time:
        logger.warning(
            "订单快照缺少 InsertTime/TradingDay，无法验证报单时间，跳过业务键关联"
            "（OrderRef=%s，候选 %d 个无 OrderRef 本地订单）",
            raw.get("OrderRef"),
            len(candidates),
        )
        return None, False
    matched = [
        (order_id, created_at)
        for order_id, created_at in candidates
        if _time_matches(raw, created_at)
    ]
    if len(matched) == 1:
        logger.warning(
            "订单快照无三件套，按 contract/direction/offset/quantity/时间 唯一关联"
            "无 OrderRef 的本地活动订单 %s（OrderRef=%s，不生成外部重复行）",
            matched[0][0],
            raw.get("OrderRef"),
        )
        return matched[0][0], False
    if len(matched) > 1:
        logger.warning(
            "订单快照业务键匹配到 %d 个无 OrderRef 的本地订单，不猜测合并"
            "（OrderRef=%s，需人工核对；三件套完整时另建外部行）",
            len(matched),
            raw.get("OrderRef"),
        )
        return None, True
    logger.warning(
        "订单快照业务键有 %d 个无 OrderRef 的本地候选，但报单时间无法校验匹配，"
        "已跳过关联（OrderRef=%s，不猜测）",
        len(candidates),
        raw.get("OrderRef"),
    )
    return None, False


def _resolve_order_id(
    raw: Mapping[str, Any],
    *,
    by_key: dict[tuple[int, int, str], str],
    by_ref: dict[str, list[str]],
    by_ref_unbound: dict[str, list[str]],
    snapshot_refs: dict[str, list[str]],
    unbound_no_ref: dict[tuple[str, str, str, Decimal], list[tuple[str, datetime | None]]] | None = None,
    active_order_ids: set[str] | None = None,
) -> tuple[str | None, bool]:
    """订单快照 → (本地 order_id, 是否外部订单)。

    P1-4：三件套不命中但 OrderRef 在本地唯一时，说明本地订单缺
    FrontID/SessionID（旧数据/回填未完成）——按唯一 OrderRef 复用本地行，
    由后续 upsert 回填三件套；绝不生成 ``ctp:{front}:{session}:{ref}`` 重复行。
    P0-4：本地订单完全没有 OrderRef（提交投影失败期间由成交补记产生）时，
    按 contract/direction/offset/quantity/时间 唯一关联，避免生成重复行。
    B2：三件套完整的订单快照优先按三件套插入/更新；旧的无三件套行业务键
    歧义时不得跳过快照，而是按三件套创建/更新外部订单行（成交随后按
    快照 OrderRef 关联，避免生成 ctp:trade:* 占位订单）。
    """
    ref = str(raw.get("OrderRef") or "").strip()
    if not ref:
        return None, False
    front_id = _int(raw.get("FrontID"))
    session_id = _int(raw.get("SessionID"))
    if front_id and session_id:
        key = (front_id, session_id, ref)
        if key in by_key:
            return by_key[key], False
        # 只按“缺三件套”的本地订单回填；已有完整但不同会话的订单可能是
        # 同 OrderRef 的另一笔柜台订单，不能合并成一行。
        unbound = by_ref_unbound.get(ref, [])
        if len(unbound) == 1:
            logger.warning(
                "订单快照三件套未命中，按唯一 OrderRef=%s 复用缺三件套的本地订单并回填 "
                "FrontID=%s SessionID=%s（不生成外部重复行）",
                ref,
                front_id,
                session_id,
            )
            return unbound[0], False
        if len(unbound) > 1:
            logger.warning(
                "订单快照 OrderRef=%s 对应 %d 个缺三件套的本地订单，不猜测合并；"
                "按三件套创建/更新外部订单行（FrontID=%s SessionID=%s）",
                ref,
                len(unbound),
                front_id,
                session_id,
            )
        else:
            # OrderRef 已被其他本地行占用时不能再按业务键关联（可能是 ref 复用）。
            if not by_ref.get(ref) and unbound_no_ref:
                matched_id, ambiguous = _match_unbound_no_ref(
                    raw, unbound_no_ref=unbound_no_ref
                )
                if matched_id is not None:
                    return matched_id, False
                if ambiguous:
                    # B2：旧行业务键歧义不是跳过完整三件套快照的理由；
                    # 不猜旧行，直接按三件套建外部行，避免成交补拉落到占位订单。
                    logger.warning(
                        "订单快照三件套完整但业务键匹配到多个无 OrderRef 的本地订单，"
                        "不猜测合并；按三件套创建外部订单 "
                        "FrontID=%s SessionID=%s OrderRef=%s",
                        front_id,
                        session_id,
                        ref,
                    )
        external = _external_order_id(front_id, session_id, ref)
        snapshot_refs.setdefault(ref, [])
        if external not in snapshot_refs[ref]:
            snapshot_refs[ref].append(external)
        return external, True
    # 缺 FrontID/SessionID 时只能按 OrderRef 关联。B6：只允许关联活动单；
    # 历史终态行即使 ref 相同也不得回填（OrderRef 可能被新会话复用）。
    local = [
        order_id
        for order_id in by_ref.get(ref, [])
        if active_order_ids is None or order_id in active_order_ids
    ]
    if len(local) == 1:
        return local[0], False
    if len(local) > 1:
        logger.warning(
            "订单快照缺三件套且 OrderRef=%s 对应多个本地活动订单，不猜测、已跳过",
            ref,
        )
        return None, False
    if by_ref.get(ref):
        logger.warning(
            "订单快照缺三件套且 OrderRef=%s 只命中本地终态订单，拒绝回填三件套"
            "（历史行不可被新外部单占用）",
            ref,
        )
        return None, False
    if unbound_no_ref:
        matched_id, ambiguous = _match_unbound_no_ref(raw, unbound_no_ref=unbound_no_ref)
        if ambiguous:
            return None, False
        if matched_id is not None:
            return matched_id, False
    return None, False


def _resolve_trade_order_id(
    raw: Mapping[str, Any],
    *,
    by_ref: dict[str, list[str]],
    snapshot_refs: dict[str, list[str]],
) -> str | None:
    """成交快照 → 订单 id（成交无 FrontID/SessionID，只能按 OrderRef 关联）。"""
    ref = str(raw.get("OrderRef") or "").strip()
    if not ref:
        return None
    from_snapshot = snapshot_refs.get(ref, [])
    if len(from_snapshot) == 1:
        return from_snapshot[0]
    if len(from_snapshot) > 1:
        # P1-4：同一 OrderRef 在多会话订单快照中出现，不能猜成交归属。
        logger.warning(
            "成交快照 OrderRef=%s 对应多个会话订单快照（%d），不猜测、已跳过",
            ref,
            len(from_snapshot),
        )
        return None
    local = by_ref.get(ref, [])
    if len(local) == 1:
        return local[0]
    if len(local) > 1:
        # 跨会话同一 OrderRef 多候选：直接挂外部键会把成交合并到错误订单，
        # 宁可跳过留待 W2-11 人工/后续修复通道处理。
        logger.warning(
            "成交快照 OrderRef=%s 对应多个本地订单（%d），不猜测、已跳过",
            ref,
            len(local),
        )
        return None
    # 唯一候选：外部订单（订单快照缺失时使用稳定 ref 键）
    return f"ctp:trade:{ref}"


async def _promote_fill_status(session: Any, order_pk: int) -> None:
    """成交补拉后按累计量推进状态（不回退终态；超量订单保持 PARTIAL）。"""
    order = (
        await session.execute(select(Order).where(Order.id == order_pk))
    ).scalar_one_or_none()
    if order is None or order.status not in ("PENDING", "SUBMITTED", "PARTIAL"):
        return
    if order.filled_quantity <= 0:
        return
    if order.reject_reason and "委托量未知" in order.reject_reason:
        # 占位订单（提交投影/订单快照缺失）：不能按 filled == quantity 提升为
        # 正常 FILLED，保持 PARTIAL 让对账/人工发现委托量未知。
        return
    # P0-4：成交累计超过委托量时不得提升为 FILLED（否则看起来像正常全成，
    # 对账也无法发现超量）。refresh_order_fill 已写 P0 风险事件。
    total = (
        await session.execute(
            select(func.coalesce(func.sum(Trade.quantity), 0)).where(
                Trade.order_pk == order_pk
            )
        )
    ).scalar_one()
    if Decimal(str(total)) > Decimal(str(order.quantity)):
        return
    await session.execute(
        update(Order)
        .where(
            Order.id == order_pk,
            Order.status.in_(("PENDING", "SUBMITTED", "PARTIAL")),
            Order.filled_quantity > 0,
        )
        .values(
            status=case(
                (Order.filled_quantity >= Order.quantity, "FILLED"),
                else_="PARTIAL",
            ),
            updated_at=datetime.now(UTC),
        )
    )


async def _protective_closed_quantity(session: Any, protective_id: str) -> Decimal:
    """该保护单触发后已平仓的成交量（按执行器 signal_id 关联）。

    保护单执行使用 ``signal_id = protective-{protective_id}``；成交通过
    ``trades.order_pk -> orders.signal_id`` 可精确归集，重武装后 resync
    必须用“父单累计成交量 - 已平量”而不是父单累计成交量。
    """
    return await protective_closed_quantity(protective_id, db_session=session)


async def _rebuild_protective(
    session: Any,
    order_pk: int,
    *,
    trades_trusted: bool = True,
    untrusted_reason: str | None = None,
) -> None:
    """按订单表持久化的保护单参数重建 OCO（P0-2，幂等）。

    仅对 OPEN 且 stop_loss/take_profit 非空的订单生效；同一父订单+kind
    已存在 ARMED 保护单时只更新数量，不重复建单。补拉成交（包括 FillWriter
    曾落库的重复成交）都会走这里，保证“成交有了、保护单永久缺失”不会发生。

    数量语义是**剩余保护量**：``父单累计成交量 - 该保护单已平量``。
    ``closed == 0`` 不再视为“不可信”——父单停机期间新增成交后必须扩大
    保护量；只有成交补拉出现 skipped/歧义/查询异常（``trades_trusted=False``）
    时才保留现有剩余量，并在保护单 ``error`` 上写显式可信度标记。
    """
    order = (
        await session.execute(
            select(Order)
            .where(Order.id == order_pk)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order is None or order.offset != "OPEN":
        return
    if order.stop_loss_price is None and order.take_profit_price is None:
        return
    if order.account_id is None:
        return
    filled = Decimal(str(order.filled_quantity))
    if filled <= 0:
        return
    existing_rows = (
        (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.parent_order_id == order.order_id
                )
            )
        )
        .scalars()
        .all()
    )
    quantity_by_kind: dict[str, Decimal] = {}
    trust_note = (
        "保护量保留原值（成交补拉不可信"
        + (f"：{untrusted_reason}" if untrusted_reason else "")
        + "）"
    )
    for row in existing_rows:
        if row.status != "ARMED":
            continue
        if not trades_trusted:
            # 成交投影不完整：不能按父单累计成交量覆盖，保留重武装后的剩余量；
            # 用 error 字段显式标记可信度，便于人工/后续 resync 复查。
            row.error = trust_note
            row.updated_at = datetime.now(UTC)
            quantity_by_kind[row.kind] = Decimal(str(row.quantity))
            continue
        closed = await _protective_closed_quantity(session, row.protective_id)
        # P0-D：closed == 0 是正常情况（父单停机期间新增成交、尚无平仓），
        # 必须按父单累计成交量扩大保护；只有不可信才保留原量。
        remaining = filled - closed
        if remaining <= 0:
            # 父单累计成交量已被本保护单全部平掉；不要写入 0（表约束
            # quantity > 0），保留当前值并显式标记，交由执行链路终结。
            row.error = (
                f"父单累计成交量 {filled} 已全部平仓，保留当前保护量待执行链路终结"
            )
            row.updated_at = datetime.now(UTC)
            quantity_by_kind[row.kind] = Decimal(str(row.quantity))
            continue
        quantity_by_kind[row.kind] = remaining
    await upsert_bracket_from_fill(
        parent_order_id=order.order_id,
        account_id=int(order.account_id),
        instance_id=order.instance_id,
        contract=order.contract,
        symbol=order.symbol,
        direction=order.direction,
        quantity=filled,
        stop_loss_price=order.stop_loss_price,
        take_profit_price=order.take_profit_price,
        trailing_mode=order.trailing_mode or "NONE",
        trail_distance=order.trail_distance,
        db_session=session,
        quantity_by_kind=quantity_by_kind or None,
    )


async def apply_broker_snapshot(
    snapshot: Mapping[str, Any], *, account_id: int
) -> dict[str, int]:
    """把柜台订单/成交快照幂等应用到本地 PG（不发布 trade.fill）。

    返回统计，便于日志证明“重启期间补齐了哪些数据”。
    """
    raw_orders = list(snapshot.get("orders") or [])
    raw_trades = list(snapshot.get("trades") or [])
    stats = {
        "orders": 0,
        "external_orders": 0,
        "trades": 0,
        # 外部终端（非本系统）产生的成交：识别到归属外部订单（ctp:* 键）
        # 即计数，供对账 payload 展示“本轮补账涉及的外部成交数”。
        "external_trades": 0,
        "duplicates": 0,
        "skipped": 0,
        # 成交补拉是否完整（P0-D）：缺失 TradeID/OrderRef 歧义/占位失败
        # 都会让“父单累计成交量 - 已平量”不可信，保护单重建只能保留原量。
        "trade_skipped": 0,
        # W2-07：柜台成交快照手续费来源统计（不新增 schema）。
        # missing=快照未返回 Commission；zero=柜台明确返回 0（逐笔不可得时常见）。
        "commission_missing": 0,
        "commission_zero": 0,
    }
    if not raw_orders and not raw_trades:
        return stats

    # 成交按 OrderRef 聚合，供“订单快照缺失”时构造接近真实的订单数量
    trade_totals: dict[str, Decimal] = {}
    for raw in raw_trades:
        ref = str(raw.get("OrderRef") or "").strip()
        if ref:
            trade_totals[ref] = trade_totals.get(ref, Decimal("0")) + _dec(raw.get("Volume"))

    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(Order).where(Order.account_id == account_id)
                )
            )
            .scalars()
            .all()
        )
        by_key: dict[tuple[int, int, str], str] = {}
        by_ref: dict[str, list[str]] = {}
        by_ref_unbound: dict[str, list[str]] = {}
        active_order_ids: set[str] = set()
        status_by_order_id: dict[str, str] = {}
        unbound_no_ref: dict[
            tuple[str, str, str, Decimal], list[tuple[str, datetime | None]]
        ] = {}
        for row in rows:
            if row.reject_reason == LEGACY_DUPLICATE_REASON:
                # P0-4：已合并的遗留重复行不参与快照映射，否则同一三件套
                # 会命中重复行，真正的 manual 行永远得不到状态更新。
                continue
            status_by_order_id[str(row.order_id)] = str(row.status or "").upper()
            ref = str(row.order_ref) if row.order_ref else ""
            is_active = str(row.status or "").upper() in _ACTIVE_ORDER_STATUSES
            if is_active:
                active_order_ids.add(str(row.order_id))
            if not ref:
                # P0-4：完全没有 OrderRef 的本地行（提交投影失败期间的补记行）。
                # B6：只允许非终态订单按业务键回填三件套；历史
                # FILLED/CANCELLED/REJECTED 不得被新外部快照占用。
                if not is_active:
                    continue
                unbound_no_ref.setdefault(
                    (
                        row.contract,
                        row.direction,
                        row.offset,
                        Decimal(str(row.quantity)),
                    ),
                    [],
                ).append((row.order_id, row.created_at))
                continue
            by_ref.setdefault(ref, []).append(row.order_id)
            if row.front_id is not None and row.session_id is not None:
                by_key[(int(row.front_id), int(row.session_id), ref)] = row.order_id
            elif is_active:
                # B6：缺 FrontID/SessionID 的终态行也不得被回填三件套；
                # 只有活动单可能是“提交投影缺失、等待快照补三件套”的行。
                by_ref_unbound.setdefault(ref, []).append(row.order_id)

        snapshot_refs: dict[str, list[str]] = {}
        audited_cancelled: set[str] = set()
        for raw in raw_orders:
            order_id, external = _resolve_order_id(
                raw,
                by_key=by_key,
                by_ref=by_ref,
                by_ref_unbound=by_ref_unbound,
                snapshot_refs=snapshot_refs,
                unbound_no_ref=unbound_no_ref,
                active_order_ids=active_order_ids,
            )
            if order_id is None:
                stats["skipped"] += 1
                logger.warning(
                    "订单快照无法定位本地订单（缺 OrderRef）：%s", raw.get("InstrumentID")
                )
                continue
            record = _order_record(raw, order_id=order_id, account_id=account_id)
            if record is None:
                stats["skipped"] += 1
                continue
            before_status = status_by_order_id.get(str(order_id))
            await upsert_order(session, record)
            # P2-07：重启同步的快照 upsert 同样可能把活动单置 CANCELLED；
            # 周期对账路径的 apply_cancelled_orders_from_snapshot 有审计，
            # 这里补齐同一 action，保证两条路径都可追溯。
            if (
                str(record.get("status") or "").upper() == "CANCELLED"
                and before_status in _ACTIVE_ORDER_STATUSES
                and str(order_id) not in audited_cancelled
            ):
                session.add(
                    AuditLog(
                        action="order.cancelled_from_broker_snapshot",
                        actor="trade_gateway",
                        detail={
                            "order_id": order_id,
                            "account_id": account_id,
                            "contract": record.get("contract"),
                            "order_ref": record.get("order_ref"),
                            "front_id": record.get("front_id"),
                            "session_id": record.get("session_id"),
                            "before_status": before_status,
                            "after_status": "CANCELLED",
                            "path": "resync_snapshot",
                        },
                    )
                )
                audited_cancelled.add(str(order_id))
            stats["orders"] += 1
            ref = str(raw.get("OrderRef") or "").strip()
            front_id = _int(raw.get("FrontID"))
            session_id = _int(raw.get("SessionID"))
            if external:
                stats["external_orders"] += 1
                external_key = (
                    int(raw.get("FrontID") or 0),
                    int(raw.get("SessionID") or 0),
                    str(raw.get("OrderRef") or ""),
                )
                by_key[external_key] = order_id
            elif ref:
                # P0-4：业务键/唯一 ref 关联后同步内存映射，后续成交快照
                # 不再为同一 OrderRef 生成占位订单行。
                by_ref.setdefault(ref, [])
                if order_id not in by_ref[ref]:
                    by_ref[ref].append(order_id)
                by_ref_unbound.pop(ref, None)
                if front_id and session_id:
                    by_key[(front_id, session_id, ref)] = order_id
                for key in list(unbound_no_ref):
                    unbound_no_ref[key] = [
                        item for item in unbound_no_ref[key] if item[0] != order_id
                    ]

        touched: set[int] = set()
        for raw in raw_trades:
            trade_id = str(raw.get("TradeID") or "").strip() or None
            if trade_id is None:
                # 无柜台唯一号无法幂等补拉，宁可跳过也不制造重复成交
                stats["skipped"] += 1
                stats["trade_skipped"] += 1
                logger.warning(
                    "成交快照缺少 TradeID，已跳过（无法幂等）：%s", raw.get("InstrumentID")
                )
                continue
            # P1-5：先看成交是否已存在（FillWriter 可能已落库）。已存在时只
            # 按 trades 聚合刷新订单，绝不把本轮 Volume 当 filled 写进订单。
            existing_trade = (
                await session.execute(
                    select(Trade)
                    .where(
                        Trade.trade_id == trade_id,
                        Trade.account_id == account_id,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing_trade is None:
                # 迁移前旧成交 account_id 为空：订单归属当前账号时仍按重复处理，
                # 不能让补拉把同一笔柜台成交再落一行。
                existing_trade = (
                    await session.execute(
                        select(Trade)
                        .join(Order, Trade.order_pk == Order.id)
                        .where(
                            Trade.trade_id == trade_id,
                            Trade.account_id.is_(None),
                            Order.account_id == account_id,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
            if existing_trade is not None:
                stats["duplicates"] += 1
                order_pk = int(existing_trade.order_pk)
                await refresh_order_fill(session, order_pk)
                touched.add(order_pk)
                continue
            order_id = _resolve_trade_order_id(
                raw, by_ref=by_ref, snapshot_refs=snapshot_refs
            )
            if order_id is None:
                stats["skipped"] += 1
                stats["trade_skipped"] += 1
                continue
            if order_id.startswith("ctp:"):
                # 外部订单/成交（无本地 order_id）：单独计数，便于对账状态
                # 区分“本地补账”与“外部终端补账”。
                stats["external_trades"] += 1
            order_row = (
                await session.execute(
                    select(Order.id, Order.account_id).where(Order.order_id == order_id)
                )
            ).one_or_none()
            if order_row is not None:
                # P1-2/P1-3：补拉成交的账号必须与订单归属一致；
                # 不一致时跳过并告警，绝不写跨账号成交行。
                if order_row.account_id is not None and int(order_row.account_id) != int(
                    account_id
                ):
                    stats["skipped"] += 1
                    stats["trade_skipped"] += 1
                    logger.error(
                        "成交补拉账号与订单归属不一致，已跳过：trade_id=%s order_id=%s "
                        "order_account=%s snapshot_account=%s",
                        trade_id,
                        order_id,
                        order_row.account_id,
                        account_id,
                    )
                    continue
                order_pk = int(order_row.id)
            if order_row is None:
                ref = str(raw.get("OrderRef") or "").strip()
                fallback = _external_trade_order_record(
                    raw,
                    order_id=order_id,
                    account_id=account_id,
                    order_quantity=trade_totals.get(ref, Decimal("0")),
                )
                if fallback is None:
                    stats["skipped"] += 1
                    stats["trade_skipped"] += 1
                    continue
                logger.warning(
                    "成交补拉缺少订单快照，创建占位订单 %s（委托量未知，已标记）", order_id
                )
                order_pk = await upsert_order(session, fallback)
            # W2-07：补拉成交同样保留柜台手续费；缺失/为 0 不得静默。
            raw_commission = raw.get("Commission")
            commission = _dec(raw_commission)
            if raw_commission in (None, ""):
                stats["commission_missing"] += 1
                logger.warning(
                    "成交补拉缺少手续费（柜台快照未返回 Commission），按 0 落库："
                    "trade_id=%s order_id=%s contract=%s",
                    trade_id,
                    order_id,
                    raw.get("InstrumentID"),
                )
            elif commission == Decimal("0"):
                stats["commission_zero"] += 1
                logger.warning(
                    "成交补拉手续费为 0（柜台明确返回），请用结算单/资金流水核对："
                    "trade_id=%s order_id=%s contract=%s",
                    trade_id,
                    order_id,
                    raw.get("InstrumentID"),
                )
            inserted = await insert_trade_if_new(
                session,
                order_pk=order_pk,
                account_id=account_id,
                quantity=_dec(raw.get("Volume")),
                price=_dec(raw.get("Price")),
                commission=commission,
                trade_id=trade_id,
                trade_date=str(raw.get("TradeDate") or "") or None,
                ts=_parse_trade_ts(raw.get("TradeDate"), raw.get("TradeTime")),
            )
            if not inserted:
                # 并发/重复：成交已在，刷新订单即可（不追加统计）。
                stats["duplicates"] += 1
                await refresh_order_fill(session, order_pk)
                touched.add(order_pk)
                continue
            stats["trades"] += 1
            await refresh_order_fill(session, order_pk)
            touched.add(order_pk)

        for order_pk in touched:
            await _promote_fill_status(session, order_pk)
        # P0-2：补拉成交同样要按订单表参数重建保护单；重复补拉幂等。
        # P0-D：成交补拉有 skipped/歧义时，数量口径不可信，只保留原剩余量。
        trades_trusted = stats["trade_skipped"] == 0
        untrusted_reason = (
            f"成交补拉跳过 {stats['trade_skipped']} 条（缺 TradeID/OrderRef 歧义等）"
            if not trades_trusted
            else None
        )
        for order_pk in touched:
            await _rebuild_protective(
                session,
                order_pk,
                trades_trusted=trades_trusted,
                untrusted_reason=untrusted_reason,
            )

    logger.info(
        "柜台快照已应用 account=%s：订单 %d（外部 %d），成交新增 %d，重复 %d，跳过 %d，"
        "手续费缺失 %d，手续费为零 %d",
        account_id,
        stats["orders"],
        stats["external_orders"],
        stats["trades"],
        stats["duplicates"],
        stats["skipped"],
        stats["commission_missing"],
        stats["commission_zero"],
    )
    return stats


__all__ = [
    "apply_broker_snapshot",
    "apply_cancelled_orders_from_snapshot",
    "cancelled_snapshot_keys",
]
