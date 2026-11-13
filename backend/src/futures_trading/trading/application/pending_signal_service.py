"""PENDING 信号持久化（F-82 A1-6b/6c）。

DB 是 PENDING 的唯一真相，沙箱 ``runtime.pending`` 只是镜像（INV-82-13）。
父进程 ``strategy_core`` 通过本模块完成：

- 创建/合并/反向替代：final 且不可交易时冻结快照；``signal_id`` 唯一 +
  活动部分唯一索引保证重复落库不会产生第二个活动意图（INV-82-8/9/16）。
  同向同合约保留最早一条（D-82-8 A），反向新信号在同一事务把旧 ``PENDING``
  置 ``SUPERSEDED`` 再插入；换月（不同 contract）不合并。
- 执行：``PENDING → EXECUTING`` 必须先提交成功，父进程之后才 publish 订单
  （INV-82-11）；publish 成功后再落 ``EXECUTED``。
- 过期/取消：``expires_at`` 到期（D-82-10）→ ``EXPIRED``；实例停止/用户禁用/
  实盘权限撤销/账号切换 → ACTIVE（``PENDING``/``EXECUTING``）一律 ``CANCELLED``
  （INV-82-12/INV-16-9），重启后不得再执行。
- 启动：只注入 ``status='PENDING'`` 的记录；``EXECUTING`` 表示订单已在途，
  重启后不得再次执行（交 A1-4 出口幂等/对账）。

所有状态变更都在与 PENDING 同事务内写 ``audit_log``/``risk_events``，
不静默丢弃意图（6c 验收 A1-82-15/16/19/20/21）。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    Instrument,
    RiskEvent,
    StrategyInstance,
    StrategyPendingSignal,
    TradeAccount,
    WebUser,
)
from .account_environment import effective_environment
from .strategy_runtime import (
    DEFAULT_GAP_ATR_MULT,
    DEFAULT_GAP_PCT,
    PENDING_EXPIRY_DAYS,
)

logger = logging.getLogger(__name__)

ACTIVE_PENDING_STATUSES = ("PENDING", "EXECUTING")
# W-MA-A/B：账号切换后旧实例转 DRAINING（不再产生新 OPEN，但继续消费已落库
# 减仓/保护）。DRAINING 仍属“在线实例”，其减仓 PENDING 不得被巡检取消；
# 本批不把它并入 strategy_service.ACTIVE_STATUSES（配额口径属 W-MA-D）。
DRAINING_STATUS = "DRAINING"
ONLINE_INSTANCE_STATUSES = ("STARTING", "RECOVERING", "RUNNING", DRAINING_STATUS)
# 可写入的目标状态：6b 执行态 + 6c 合并/过期/取消态。
TRANSITION_STATUSES = (
    "EXECUTING",
    "EXECUTED",
    "REJECTED",
    "DISCARDED",
    "SUPERSEDED",
    "EXPIRED",
    "CANCELLED",
)
RISK_PENDING_STORE_UNAVAILABLE = "PENDING_STORE_UNAVAILABLE"
# 6c 风险事件 rule（与设计 §1A.9 表格一致）。
RISK_PENDING_MERGED = "PENDING_MERGED"
RISK_PENDING_SUPERSEDED = "PENDING_SUPERSEDED"
RISK_PENDING_EXPIRED = "PENDING_NO_MARKET"
RISK_PENDING_CANCELLED = "PENDING_CANCELLED"
RISK_PENDING_ACCOUNT_ISOLATED = "PENDING_ACCOUNT_ISOLATED"

AUDIT_PENDING_CREATED = "strategy.pending_created"
AUDIT_PENDING_DUPLICATE = "strategy.pending_duplicate_signal"
AUDIT_PENDING_MERGED = "strategy.pending_merged"
AUDIT_PENDING_SUPERSEDED = "strategy.pending_superseded"
AUDIT_PENDING_EXECUTED = "strategy.pending_executed"
AUDIT_PENDING_EXPIRED = "strategy.pending_expired"
AUDIT_PENDING_CANCELLED = "strategy.pending_cancelled"
AUDIT_PENDING_REJECTED = "strategy.pending_rejected"
AUDIT_PENDING_ACCOUNT_ISOLATED = "strategy.pending_account_isolated"

# 取消原因（写进 PENDING.reason/审计 detail，便于人工排查）。
CANCEL_INSTANCE_STOPPED = "实例已停止"
CANCEL_USER_DISABLED = "用户已禁用"
CANCEL_LIVE_DISABLED = "实盘权限已撤销"
CANCEL_ACCOUNT_INACTIVE = "交易账号已停用/切换"
CANCEL_ACCOUNT_MISSING = "实例缺少绑定账号"
# 切换后旧账号为 retained：只允许减仓意图继续；OPEN/UNKNOWN 一律取消
# （用户 2026-11-13 裁决，覆盖设计页 Q2 的“允许执行”建议）。
CANCEL_ACCOUNT_RETAINED_OPEN = "交易账号已切换，未执行的开仓意图不执行"


def _audit(session: Any, action: str, detail: dict[str, Any], actor: str = "system") -> None:
    session.add(AuditLog(action=action, actor=actor, detail=dict(detail)))


def _risk(
    session: Any,
    rule: str,
    severity: str,
    instance_id: str | None,
    detail: dict[str, Any],
) -> None:
    session.add(
        RiskEvent(rule=rule, severity=severity, instance_id=instance_id, detail=dict(detail))
    )


def _pending_detail(row: Any, **extra: Any) -> dict[str, Any]:
    """PENDING 行/记录 → 审计/风险事件 detail（字段与设计风险 detail 对齐）。"""
    detail = {
        "pending_id": row.pending_id,
        "signal_id": row.signal_id,
        "symbol": row.symbol,
        "contract": row.contract,
        "direction": row.direction,
    }
    detail.update(extra)
    return detail


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    return datetime.fromisoformat(str(value)).replace(tzinfo=None)


def _naive(value: datetime | None) -> datetime | None:
    """读回 timestamptz → 项目统一 naive 本地时间（C-12）。

    PG 以绝对时间点存储，驱动回读可能是 UTC；这里还原为运行环境本地墙钟
    （容器 TZ=Asia/Shanghai）后再去掉 tzinfo，避免 signal_ts 往返偏移导致
    重建 Signal 的时间失真。写入侧仍统一 naive 本地时间。
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone().replace(tzinfo=None)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def pending_row_to_payload(row: StrategyPendingSignal) -> dict[str, Any]:
    """ORM 行 → 沙箱/服务层通用 dict（时间统一 naive 本地时间）。"""
    return {
        "pending_id": row.pending_id,
        "signal_id": row.signal_id,
        "signal_reason": row.signal_reason,
        "symbol": row.symbol,
        "contract": row.contract,
        "interval_minutes": row.interval_minutes,
        "direction": row.direction,
        "intent_hint": str(row.intent_hint or "UNKNOWN").strip().upper(),
        "signal_ts": _naive(row.signal_ts),
        "signal_bar_close": Decimal(row.signal_bar_close),
        "atr14_at_signal": (
            Decimal(row.atr14_at_signal) if row.atr14_at_signal is not None else None
        ),
        "gap_atr_mult": Decimal(row.gap_atr_mult),
        "gap_pct": Decimal(row.gap_pct),
        "stop_loss": Decimal(row.stop_loss) if row.stop_loss is not None else None,
        "take_profit": Decimal(row.take_profit) if row.take_profit is not None else None,
        "trailing_mode": row.trailing_mode or "NONE",
        "trail_distance": (
            Decimal(row.trail_distance) if row.trail_distance is not None else None
        ),
        "account_id": row.account_id,
        "strategy_version_pk": row.strategy_version_pk,
        "status": row.status,
        # 6c：沙箱执行前也要判断过期（不依赖后台任务先跑）。
        "created_at": _naive(row.created_at),
        "expires_at": _naive(row.expires_at),
    }


def normalize_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """校验并规范化沙箱回传的 PENDING 快照（缺字段 fail-closed）。"""
    required = ("signal_id", "symbol", "contract", "interval_minutes", "direction")
    missing = [name for name in required if not payload.get(name)]
    if missing:
        raise ValidationError(f"PENDING 快照缺少字段：{','.join(missing)}")
    signal_bar_close = _decimal(payload.get("signal_bar_close"))
    if signal_bar_close is None or signal_bar_close <= 0:
        raise ValidationError("PENDING signal_bar_close 必须为正数")
    atr = _decimal(payload.get("atr14_at_signal"))
    if atr is not None and atr <= 0:
        atr = None
    gap_atr_mult = _decimal(payload.get("gap_atr_mult")) or DEFAULT_GAP_ATR_MULT
    gap_pct = _decimal(payload.get("gap_pct")) or DEFAULT_GAP_PCT
    return {
        "pending_id": str(payload.get("pending_id") or f"pnd-{uuid.uuid4().hex[:24]}"),
        "signal_id": str(payload["signal_id"]),
        "signal_reason": str(payload.get("signal_reason") or ""),
        "symbol": str(payload["symbol"]),
        "contract": str(payload["contract"]),
        "interval_minutes": int(payload["interval_minutes"]),
        "direction": str(payload["direction"]),
        "intent_hint": str(payload.get("intent_hint") or "UNKNOWN").strip().upper(),
        "signal_ts": _datetime(payload["signal_ts"]),
        "signal_bar_close": signal_bar_close,
        "atr14_at_signal": atr,
        "gap_atr_mult": gap_atr_mult,
        "gap_pct": gap_pct,
        "stop_loss": _decimal(payload.get("stop_loss")),
        "take_profit": _decimal(payload.get("take_profit")),
        "trailing_mode": str(payload.get("trailing_mode") or "NONE"),
        "trail_distance": _decimal(payload.get("trail_distance")),
    }


async def create_pending(
    *,
    instance_id: str,
    owner_id: int | None,
    account_id: int | None,
    strategy_version_pk: int | None,
    snapshot: dict[str, Any],
) -> bool:
    """插入一条 PENDING；合并/重复时不新增记录。

    返回 True 表示本次真正插入。``signal_id`` 重复或同向同合约活动意图
    已存在时返回 False，并写审计/风险事件（不静默）；反向新信号会在同一
    事务把旧 ``PENDING`` 置 ``SUPERSEDED`` 后插入新记录。
    """
    async with database.session() as session:
        result = await _apply_create(
            session,
            {"pending": snapshot},
            instance_id=instance_id,
            owner_id=owner_id,
            account_id=account_id,
            strategy_version_pk=strategy_version_pk,
        )
    return bool(result.get("applied"))


async def load_pending_for_instance(
    instance_id: str, *, account_id: int | None = None
) -> list[dict[str, Any]]:
    """启动时加载可执行 PENDING（只取 status='PENDING'；EXECUTING 交对账）。

    INV-82-15：必须按运行期绑定账号过滤，否则停机换账号后会把 A 账号的
    PENDING 用 B 账号下单。``account_id=None`` 表示实例没有绑定账号（历史/
    异常数据），一律不加载（fail-closed）；有账号时只加载完全相等的记录，
    历史 NULL 记录不加载，绝不跨账号执行。
    """
    if account_id is None:
        return []
    async with database.session() as session:
        stmt = select(StrategyPendingSignal).where(
            StrategyPendingSignal.instance_id == instance_id,
            StrategyPendingSignal.status == "PENDING",
            StrategyPendingSignal.account_id == account_id,
        )
        rows = (
            (
                await session.execute(
                    stmt.order_by(
                        StrategyPendingSignal.created_at, StrategyPendingSignal.id
                    )
                )
            )
            .scalars()
            .all()
        )
        return [pending_row_to_payload(row) for row in rows]


async def load_instrument_gap_limits(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """读取品种级 gap 阈值（D-82-12）；缺失/为空时由沙箱回退默认值。"""
    unique = sorted({str(symbol) for symbol in symbols if symbol})
    if not unique:
        return {}
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(Instrument.symbol, Instrument.gap_limits)
                    .where(
                        Instrument.symbol.in_(unique),
                        Instrument.gap_limits.is_not(None),
                    )
                    .order_by(Instrument.id)
                )
            )
            .all()
        )
    limits: dict[str, dict[str, Any]] = {}
    for symbol, value in rows:
        if isinstance(value, dict):
            limits[str(symbol)] = dict(value)
    return limits


def _account_filter(account_id: int | None) -> Any:
    """账号隔离谓词（6b 语义）：None 只匹配 NULL（无绑定账号的历史记录）。"""
    if account_id is None:
        return StrategyPendingSignal.account_id.is_(None)
    return StrategyPendingSignal.account_id == account_id


async def _find_active_same_direction(
    session: Any,
    *,
    instance_id: str,
    symbol: str,
    contract: str,
    direction: str,
    account_id: int | None,
) -> Any:
    """同实例同品种同合约同方向且同账号的活动记录（最早一条；含 EXECUTING）。

    账号隔离：A 账号在途的同向订单不得吞掉 B 账号的新意图（INV-82-15）。
    """
    return (
        await session.execute(
            select(
                StrategyPendingSignal.pending_id,
                StrategyPendingSignal.signal_id,
                StrategyPendingSignal.status,
                StrategyPendingSignal.account_id,
                StrategyPendingSignal.created_at,
            )
            .where(
                StrategyPendingSignal.instance_id == instance_id,
                StrategyPendingSignal.symbol == symbol,
                StrategyPendingSignal.contract == contract,
                StrategyPendingSignal.direction == direction,
                StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES),
                _account_filter(account_id),
            )
            .order_by(StrategyPendingSignal.created_at, StrategyPendingSignal.id)
            .limit(1)
        )
    ).one_or_none()


async def _find_other_account_active(
    session: Any,
    *,
    instance_id: str,
    symbol: str,
    contract: str,
    direction: str,
    account_id: int | None,
) -> Any:
    """同向活动意图属于其它账号（跨账号不合并，仅留痕）。"""
    stmt = select(
        StrategyPendingSignal.pending_id,
        StrategyPendingSignal.signal_id,
        StrategyPendingSignal.status,
        StrategyPendingSignal.account_id,
    ).where(
        StrategyPendingSignal.instance_id == instance_id,
        StrategyPendingSignal.symbol == symbol,
        StrategyPendingSignal.contract == contract,
        StrategyPendingSignal.direction == direction,
        StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES),
    )
    if account_id is None:
        stmt = stmt.where(StrategyPendingSignal.account_id.is_not(None))
    else:
        stmt = stmt.where(
            StrategyPendingSignal.account_id.is_(None)
            | (StrategyPendingSignal.account_id != account_id)
        )
    return (
        await session.execute(
            stmt.order_by(StrategyPendingSignal.created_at, StrategyPendingSignal.id).limit(1)
        )
    ).one_or_none()


async def _merge_into(
    session: Any,
    *,
    instance_id: str,
    existing: Any,
    data: dict[str, Any],
) -> dict[str, Any]:
    """同向同合约合并：保留最早一条，新信号只留审计/风险事件（D-82-8 A）。"""
    detail = {
        "instance_id": instance_id,
        "kept_pending_id": existing.pending_id,
        "kept_signal_id": existing.signal_id,
        "kept_status": existing.status,
        "dropped_pending_id": data["pending_id"],
        "dropped_signal_id": data["signal_id"],
        "symbol": data["symbol"],
        "contract": data["contract"],
        "direction": data["direction"],
        "signal_ts": data["signal_ts"].isoformat(),
        "rule": "同向同合约合并，保留最早",
    }
    _audit(session, AUDIT_PENDING_MERGED, detail)
    _risk(session, RISK_PENDING_MERGED, "P2", instance_id, detail)
    return {
        "pending_id": existing.pending_id,
        "status": existing.status,
        "applied": False,
        "order_ids": [],
        "account_id": existing.account_id,
        "merged": True,
        "superseded": [],
    }


async def _apply_create(
    session: Any,
    op: dict[str, Any],
    *,
    instance_id: str,
    owner_id: int | None,
    account_id: int | None,
    strategy_version_pk: int | None,
) -> dict[str, Any]:
    """创建 PENDING，处理同向合并/反向替代，返回落库结果（不静默）。

    返回值供父进程观测（``applied=False`` 表示没有新增活动意图）：
    ``{"pending_id", "status", "applied", "order_ids", "account_id",
    "merged", "superseded"}``。
    """
    data = normalize_snapshot(dict(op.get("pending") or {}))
    now = datetime.now()

    # 1) signal_id 幂等：同一信号重复落库不再新增，也不替代任何活动意图。
    duplicate = (
        await session.execute(
            select(
                StrategyPendingSignal.pending_id,
                StrategyPendingSignal.status,
                StrategyPendingSignal.account_id,
            ).where(StrategyPendingSignal.signal_id == data["signal_id"])
        )
    ).one_or_none()
    if duplicate is not None:
        _audit(
            session,
            AUDIT_PENDING_DUPLICATE,
            {
                "instance_id": instance_id,
                **_pending_detail_for_data(data),
                "existing_pending_id": duplicate.pending_id,
                "existing_status": duplicate.status,
                "rule": "signal_id 已存在，忽略重复落库",
            },
        )
        return {
            "pending_id": duplicate.pending_id,
            "status": duplicate.status,
            "applied": False,
            "order_ids": [],
            "account_id": duplicate.account_id,
            "merged": True,
            "superseded": [],
        }

    # 2) 同向同合约活动意图已存在：保留最早一条（含在途 EXECUTING）。
    same = await _find_active_same_direction(
        session,
        instance_id=instance_id,
        symbol=data["symbol"],
        contract=data["contract"],
        direction=data["direction"],
        account_id=account_id,
    )
    if same is not None:
        return await _merge_into(
            session, instance_id=instance_id, existing=same, data=data
        )
    other = await _find_other_account_active(
        session,
        instance_id=instance_id,
        symbol=data["symbol"],
        contract=data["contract"],
        direction=data["direction"],
        account_id=account_id,
    )
    if other is not None:
        # 跨账号同向活动：不合并，但必须留痕（账号隔离，INV-82-15）。
        detail = {
            "instance_id": instance_id,
            "kept_pending_id": other.pending_id,
            "kept_signal_id": other.signal_id,
            "kept_status": other.status,
            "kept_account_id": other.account_id,
            "new_pending_id": data["pending_id"],
            "new_signal_id": data["signal_id"],
            "new_account_id": account_id,
            "symbol": data["symbol"],
            "contract": data["contract"],
            "direction": data["direction"],
            "rule": "跨账号同向活动不合并（账号隔离）",
        }
        _audit(session, AUDIT_PENDING_ACCOUNT_ISOLATED, detail)
        _risk(session, RISK_PENDING_ACCOUNT_ISOLATED, "P2", instance_id, detail)

    # 3) 反向替代：同一事务把旧 PENDING 置 SUPERSEDED，保证净敞口意图唯一。
    #    只处理 PENDING（未执行）；EXECUTING 订单已在途，不得在 DB 层抹掉。
    reversed_rows = (
        await session.execute(
            select(
                StrategyPendingSignal.pending_id,
                StrategyPendingSignal.signal_id,
                StrategyPendingSignal.symbol,
                StrategyPendingSignal.contract,
                StrategyPendingSignal.direction,
            ).where(
                StrategyPendingSignal.instance_id == instance_id,
                StrategyPendingSignal.symbol == data["symbol"],
                StrategyPendingSignal.contract == data["contract"],
                StrategyPendingSignal.status == "PENDING",
                StrategyPendingSignal.direction != data["direction"],
                # 账号隔离：不得替代其它账号挂起的意图。
                _account_filter(account_id),
            )
        )
    ).all()
    superseded: list[str] = []
    for row in reversed_rows:
        result = await session.execute(
            update(StrategyPendingSignal)
            .where(
                StrategyPendingSignal.pending_id == row.pending_id,
                StrategyPendingSignal.status == "PENDING",
            )
            .values(
                status="SUPERSEDED",
                reason=f"反向新信号替代 signal_id={data['signal_id']}",
                risk_rule=RISK_PENDING_SUPERSEDED,
                updated_at=now,
            )
        )
        if not getattr(result, "rowcount", 0):
            continue  # 并发下已被执行/取消：不覆盖终态。
        superseded.append(row.pending_id)
        detail = {
            "instance_id": instance_id,
            **_pending_detail(row),
            "new_pending_id": data["pending_id"],
            "new_signal_id": data["signal_id"],
            "new_direction": data["direction"],
            "rule": "反向新信号替代旧 PENDING",
        }
        _audit(session, AUDIT_PENDING_SUPERSEDED, detail)
        _risk(session, RISK_PENDING_SUPERSEDED, "P2", instance_id, detail)

    # 4) 插入新记录；并发下若唯一索引冲突则回退到合并/重复审计。
    values = {
        **data,
        "instance_id": instance_id,
        "owner_id": owner_id,
        "account_id": account_id,
        "strategy_version_pk": strategy_version_pk,
        "status": "PENDING",
        "expires_at": now + timedelta(days=PENDING_EXPIRY_DAYS),
        "created_at": now,
        "updated_at": now,
    }
    result = await session.execute(
        pg_insert(StrategyPendingSignal).values(**values).on_conflict_do_nothing()
    )
    if getattr(result, "rowcount", 0):
        _audit(
            session,
            AUDIT_PENDING_CREATED,
            {
                "instance_id": instance_id,
                **_pending_detail_for_data(data),
                "signal_ts": data["signal_ts"].isoformat(),
                "expires_at": (now + timedelta(days=PENDING_EXPIRY_DAYS)).isoformat(),
                "account_id": account_id,
                "superseded": list(superseded),
            },
        )
        return {
            "pending_id": data["pending_id"],
            "status": "PENDING",
            "applied": True,
            "order_ids": [],
            "account_id": account_id,
            "merged": False,
            "superseded": superseded,
        }

    # 并发兜底：重新读取冲突行并留痕（同实例单 worker，正常路径不会到这里）。
    duplicate = (
        await session.execute(
            select(
                StrategyPendingSignal.pending_id,
                StrategyPendingSignal.status,
                StrategyPendingSignal.account_id,
            ).where(StrategyPendingSignal.signal_id == data["signal_id"])
        )
    ).one_or_none()
    if duplicate is not None:
        _audit(
            session,
            AUDIT_PENDING_DUPLICATE,
            {
                "instance_id": instance_id,
                **_pending_detail_for_data(data),
                "existing_pending_id": duplicate.pending_id,
                "existing_status": duplicate.status,
                "rule": "并发插入冲突：signal_id 已存在",
            },
        )
        return {
            "pending_id": duplicate.pending_id,
            "status": duplicate.status,
            "applied": False,
            "order_ids": [],
            "account_id": duplicate.account_id,
            "merged": True,
            "superseded": superseded,
        }
    same = await _find_active_same_direction(
        session,
        instance_id=instance_id,
        symbol=data["symbol"],
        contract=data["contract"],
        direction=data["direction"],
        account_id=account_id,
    )
    if same is not None:
        merged = await _merge_into(
            session, instance_id=instance_id, existing=same, data=data
        )
        merged["superseded"] = superseded
        return merged
    # 唯一索引冲突但查不到同键行：保守返回未插入，父进程不会发布订单。
    _audit(
        session,
        AUDIT_PENDING_DUPLICATE,
        {
            "instance_id": instance_id,
            **_pending_detail_for_data(data),
            "rule": "唯一索引冲突且无法定位既有记录",
        },
    )
    return {
        "pending_id": data["pending_id"],
        "status": "PENDING",
        "applied": False,
        "order_ids": [],
        "account_id": account_id,
        "merged": True,
        "superseded": superseded,
    }


def _pending_detail_for_data(data: dict[str, Any]) -> dict[str, Any]:
    """尚未落库的 PENDING 快照 → 审计 detail。"""
    return {
        "pending_id": data["pending_id"],
        "signal_id": data["signal_id"],
        "symbol": data["symbol"],
        "contract": data["contract"],
        "direction": data["direction"],
    }


def _transition_values(op: dict[str, Any]) -> dict[str, Any]:
    status = str(op.get("status") or "").upper()
    if status not in TRANSITION_STATUSES:
        raise ValidationError(f"非法 PENDING 目标状态：{status}")
    order_ids = [str(item) for item in (op.get("order_ids") or []) if item]
    values: dict[str, Any] = {
        "status": status,
        "updated_at": datetime.now(),
        "order_ids": ",".join(order_ids) if order_ids else None,
        "reason": str(op["reason"]) if op.get("reason") else None,
        "risk_rule": str(op["risk_rule"]) if op.get("risk_rule") else None,
    }
    for field in ("first_price", "gap_abs", "gap_ratio"):
        value = _decimal(op.get(field))
        if value is not None:
            values[field] = value
    gap_mode = op.get("gap_mode")
    if gap_mode:
        values["gap_mode"] = str(gap_mode)
    return values


async def apply_pending_ops(
    instance_id: str,
    ops: list[dict[str, Any]],
    *,
    owner_id: int | None,
    account_id: int | None,
    strategy_version_pk: int | None,
) -> list[dict[str, Any]]:
    """在一个事务内落库创建/状态迁移 + 审计/风险事件，返回处理结果。

    返回项：``{"pending_id", "status", "applied", "order_ids", "account_id"}``，
    create 项额外带 ``merged``/``superseded``。``applied=False`` 表示 DB 中记录
    已是其它状态（重复 final/重启陈旧镜像/已被合并），父进程必须丢弃该项对应
    的订单，不得再次 publish。create 的返回值必须保留，便于观测合并/替代。
    """
    results: list[dict[str, Any]] = []
    async with database.session() as session:
        for op in ops:
            kind = str(op.get("op") or "")
            if kind == "create":
                results.append(
                    await _apply_create(
                        session,
                        op,
                        instance_id=instance_id,
                        owner_id=owner_id,
                        account_id=account_id,
                        strategy_version_pk=strategy_version_pk,
                    )
                )
                continue
            if kind != "transition":
                raise ValidationError(f"未知 PENDING 操作：{kind}")
            pending_id = str(op.get("pending_id") or "")
            if not pending_id:
                raise ValidationError("PENDING transition 缺少 pending_id")
            values = _transition_values(op)
            record = (
                await session.execute(
                    select(
                        StrategyPendingSignal.pending_id,
                        StrategyPendingSignal.account_id,
                        StrategyPendingSignal.status,
                        StrategyPendingSignal.signal_id,
                        StrategyPendingSignal.symbol,
                        StrategyPendingSignal.contract,
                        StrategyPendingSignal.direction,
                    ).where(
                        StrategyPendingSignal.pending_id == pending_id,
                        StrategyPendingSignal.instance_id == instance_id,
                    )
                )
            ).one_or_none()
            result = await session.execute(
                update(StrategyPendingSignal)
                .where(
                    StrategyPendingSignal.pending_id == pending_id,
                    StrategyPendingSignal.instance_id == instance_id,
                    StrategyPendingSignal.status == "PENDING",
                )
                .values(**values)
            )
            applied = bool(getattr(result, "rowcount", 0))
            order_ids = [str(item) for item in (op.get("order_ids") or []) if item]
            results.append(
                {
                    "pending_id": pending_id,
                    "status": values["status"],
                    "applied": applied,
                    "order_ids": order_ids,
                    # 发布侧必须使用 PENDING 快照账号，不能由运行期账号覆盖。
                    "account_id": record.account_id if record is not None else None,
                }
            )
            # 只有真正发生状态迁移时才写风险事件/审计；陈旧镜像重复上报不得
            # 重复污染审计（INV-82-13：DB 才是真相）。
            if not applied or record is None:
                continue
            risk = op.get("risk") or {}
            if risk:
                session.add(
                    RiskEvent(
                        rule=str(risk.get("rule") or "PENDING_RISK"),
                        severity=str(risk.get("severity") or "P1"),
                        instance_id=instance_id,
                        detail=dict(risk.get("detail") or {}),
                    )
                )
            if values["status"] in {"SUPERSEDED", "EXPIRED", "CANCELLED", "REJECTED"}:
                action = {
                    "SUPERSEDED": AUDIT_PENDING_SUPERSEDED,
                    "EXPIRED": AUDIT_PENDING_EXPIRED,
                    "CANCELLED": AUDIT_PENDING_CANCELLED,
                    "REJECTED": AUDIT_PENDING_REJECTED,
                }[values["status"]]
                _audit(
                    session,
                    action,
                    {
                        "instance_id": instance_id,
                        **_pending_detail(record),
                        "status": values["status"],
                        "reason": values.get("reason"),
                        "risk_rule": values.get("risk_rule"),
                    },
                )
    return results


async def mark_pending_executed(transitions: list[dict[str, Any]]) -> None:
    """publish 成功后把已交出口的 PENDING 从 EXECUTING 推进到 EXECUTED。

    同事务写 ``strategy.pending_executed`` 审计（含 order_ids）。失败不抛：
    订单已发，DB 停留在 EXECUTING 是设计允许状态（交对账），由调用方记录日志。
    """
    executed = [
        item
        for item in transitions
        if item.get("applied") and item.get("status") == "EXECUTING"
    ]
    if not executed:
        return
    pending_ids = [str(item["pending_id"]) for item in executed]
    async with database.session() as session:
        await session.execute(
            update(StrategyPendingSignal)
            .where(
                StrategyPendingSignal.pending_id.in_(pending_ids),
                StrategyPendingSignal.status == "EXECUTING",
            )
            .values(status="EXECUTED", updated_at=datetime.now())
        )
        _audit(
            session,
            AUDIT_PENDING_EXECUTED,
            {
                "pending_ids": pending_ids,
                "order_ids": [
                    str(order_id)
                    for item in executed
                    for order_id in (item.get("order_ids") or [])
                ],
            },
        )


async def expire_pending(
    *, now: datetime | None = None, instance_id: str | None = None
) -> list[dict[str, Any]]:
    """把超过 ``expires_at`` 的 PENDING 置 EXPIRED（D-82-10，不执行）。

    以 DB 状态为唯一起点，重启后 supervisor 启动即清理；不依赖内存定时器。
    ``UPDATE ... RETURNING`` 保证并发执行中的记录（已被 EXECUTING）不会被误判。
    """
    moment = now or datetime.now()
    async with database.session() as session:
        stmt = (
            update(StrategyPendingSignal)
            .where(
                StrategyPendingSignal.status == "PENDING",
                StrategyPendingSignal.expires_at <= moment,
            )
            .values(
                status="EXPIRED",
                reason="超过 expires_at 仍无可执行行情（D-82-10 兜底）",
                risk_rule=RISK_PENDING_EXPIRED,
                updated_at=moment,
            )
            .returning(
                StrategyPendingSignal.pending_id,
                StrategyPendingSignal.instance_id,
                StrategyPendingSignal.signal_id,
                StrategyPendingSignal.symbol,
                StrategyPendingSignal.contract,
                StrategyPendingSignal.direction,
                StrategyPendingSignal.account_id,
                StrategyPendingSignal.expires_at,
            )
        )
        if instance_id is not None:
            stmt = stmt.where(StrategyPendingSignal.instance_id == instance_id)
        rows = (await session.execute(stmt)).all()
        if not rows:
            return []
        expired: list[dict[str, Any]] = []
        for row in rows:
            detail = {
                "instance_id": row.instance_id,
                **_pending_detail(row),
                "expires_at": (
                    row.expires_at.isoformat() if row.expires_at is not None else None
                ),
                "account_id": row.account_id,
                "rule": "PENDING 到期未获得可执行首价，不执行",
            }
            _risk(session, RISK_PENDING_EXPIRED, "P2", row.instance_id, detail)
            expired.append(
                {
                    "pending_id": row.pending_id,
                    "instance_id": row.instance_id,
                    "signal_id": row.signal_id,
                }
            )
        _audit(
            session,
            AUDIT_PENDING_EXPIRED,
            {
                "count": len(expired),
                "pending_ids": [item["pending_id"] for item in expired],
                "instance_ids": sorted({str(item["instance_id"]) for item in expired}),
            },
        )
    return expired


async def _cancel_pending_rows(
    session: Any,
    rows: Sequence[Any],
    *,
    reason: str,
    actor: str,
    severity: str = "P2",
) -> list[dict[str, Any]]:
    """逐条把仍为 PENDING 的记录置 CANCELLED，并写风险事件/审计。"""
    now = datetime.now()
    cancelled: list[dict[str, Any]] = []
    for row in rows:
        result = await session.execute(
            update(StrategyPendingSignal)
            .where(
                StrategyPendingSignal.pending_id == row.pending_id,
                # B-016/INV-16-9：停止/切换时 PENDING 与 EXECUTING 都必须取消，
                # 已发订单不撤（D-16-7=A），但不得在重启后恢复旧意图。
                StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES),
            )
            .values(
                status="CANCELLED",
                reason=reason,
                risk_rule=RISK_PENDING_CANCELLED,
                updated_at=now,
            )
        )
        if not getattr(result, "rowcount", 0):
            continue  # 已被执行/过期/替代：不覆盖终态。
        detail = {
            "instance_id": row.instance_id,
            **_pending_detail(row),
            "reason": reason,
            "account_id": row.account_id,
        }
        _risk(session, RISK_PENDING_CANCELLED, severity, row.instance_id, detail)
        _audit(session, AUDIT_PENDING_CANCELLED, detail, actor=actor)
        cancelled.append(
            {
                "pending_id": row.pending_id,
                "instance_id": row.instance_id,
                "signal_id": row.signal_id,
            }
        )
    return cancelled


async def cancel_pending_for_instance(
    instance_id: str,
    *,
    reason: str = CANCEL_INSTANCE_STOPPED,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """实例主动 stop（含账号切换/无激活账号停机）→ 取消其全部 ACTIVE PENDING。"""
    async with database.session() as session:
        return await cancel_pending_for_instance_in_session(
            session, instance_id, reason=reason, actor=actor
        )


async def cancel_pending_for_instance_in_session(
    session: AsyncSession,
    instance_id: str,
    *,
    reason: str = CANCEL_INSTANCE_STOPPED,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消实例 ACTIVE PENDING（受控切换/停止需要与切 active 原子提交）。"""
    rows = (
        (
            await session.execute(
                select(
                    StrategyPendingSignal.pending_id,
                    StrategyPendingSignal.instance_id,
                    StrategyPendingSignal.signal_id,
                    StrategyPendingSignal.symbol,
                    StrategyPendingSignal.contract,
                    StrategyPendingSignal.direction,
                    StrategyPendingSignal.account_id,
                ).where(
                    StrategyPendingSignal.instance_id == instance_id,
                    StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES),
                )
            )
        )
        .all()
    )
    return await _cancel_pending_rows(session, rows, reason=reason, actor=actor)


async def cancel_pending_for_account_in_session(
    session: AsyncSession,
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_INACTIVE,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消账号 ACTIVE PENDING（删除账号/retained=false 使用）。"""
    rows = (
        (
            await session.execute(
                select(
                    StrategyPendingSignal.pending_id,
                    StrategyPendingSignal.instance_id,
                    StrategyPendingSignal.signal_id,
                    StrategyPendingSignal.symbol,
                    StrategyPendingSignal.contract,
                    StrategyPendingSignal.direction,
                    StrategyPendingSignal.account_id,
                ).where(
                    StrategyPendingSignal.account_id == account_id,
                    StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES),
                )
            )
        )
        .all()
    )
    return await _cancel_pending_rows(session, rows, reason=reason, actor=actor)


async def cancel_open_pending_for_account(
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_RETAINED_OPEN,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """切换后取消旧账号未执行的 OPEN/UNKNOWN PENDING（保留减仓意图）。

    ``intent_hint='CLOSE'`` 的信号是创建时已判定为减仓，切换后仍由 DRAINING
    实例执行；其余（OPEN/UNKNOWN，含空值）按开仓 fail-closed 取消。
    """
    async with database.session() as session:
        return await cancel_open_pending_for_account_in_session(
            session, account_id, reason=reason, actor=actor
        )


async def cancel_open_pending_for_account_in_session(
    session: AsyncSession,
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_RETAINED_OPEN,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消旧账号未执行的非减仓 PENDING（账号切换原子流程使用）。"""
    rows = (
        (
            await session.execute(
                select(
                    StrategyPendingSignal.pending_id,
                    StrategyPendingSignal.instance_id,
                    StrategyPendingSignal.signal_id,
                    StrategyPendingSignal.symbol,
                    StrategyPendingSignal.contract,
                    StrategyPendingSignal.direction,
                    StrategyPendingSignal.account_id,
                ).where(
                    StrategyPendingSignal.account_id == account_id,
                    StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES),
                    or_(
                        StrategyPendingSignal.intent_hint.is_(None),
                        func.upper(
                            func.trim(
                                func.coalesce(StrategyPendingSignal.intent_hint, "")
                            )
                        )
                        != "CLOSE",
                    ),
                )
            )
        )
        .all()
    )
    return await _cancel_pending_rows(session, rows, reason=reason, actor=actor)


async def cancel_pending_for_owner(
    owner_id: int,
    *,
    reason: str,
    live_only: bool = False,
    actor: str = "system",
    session: AsyncSession | None = None,
) -> list[dict[str, Any]]:
    """用户禁用/实盘权限撤销 → 取消其名下实例的 ACTIVE PENDING。

    ``live_only=True`` 只取消 LIVE 实例（D-87-2：SIM 实例不受实盘授权影响）。
    本函数只做 PENDING 取消；F-87 实例状态由 ``stop_instances_by_owner`` 停。
    ``session`` 传入时复用调用方事务（删除用户时与停实例同事务，避免
    FK 父行锁与独立事务互等）。
    """
    if session is not None:
        return await _cancel_pending_for_owner_in_session(
            session, owner_id, reason=reason, live_only=live_only, actor=actor
        )
    async with database.session() as own_session:
        return await _cancel_pending_for_owner_in_session(
            own_session, owner_id, reason=reason, live_only=live_only, actor=actor
        )


async def _cancel_pending_for_owner_in_session(
    session: AsyncSession,
    owner_id: int,
    *,
    reason: str,
    live_only: bool,
    actor: str,
) -> list[dict[str, Any]]:
    instance_query = select(StrategyInstance.instance_id).where(
        StrategyInstance.owner_id == owner_id
    )
    if live_only:
        # B-016：按绑定账号 effective_environment 判定；无绑定/账号缺失按 LIVE
        # fail-closed（与 strategy_service.list_permission_revoked_owners 一致）。
        instance_query = instance_query.outerjoin(
            TradeAccount, TradeAccount.id == StrategyInstance.account_id
        ).where(
            or_(
                StrategyInstance.account_id.is_(None),
                func.upper(func.trim(func.coalesce(TradeAccount.environment, ""))) != "SIM",
            )
        )
    rows = (
        (
            await session.execute(
                select(
                    StrategyPendingSignal.pending_id,
                    StrategyPendingSignal.instance_id,
                    StrategyPendingSignal.signal_id,
                    StrategyPendingSignal.symbol,
                    StrategyPendingSignal.contract,
                    StrategyPendingSignal.direction,
                    StrategyPendingSignal.account_id,
                ).where(
                    StrategyPendingSignal.instance_id.in_(instance_query),
                    StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES),
                )
            )
        )
        .all()
    )
    return await _cancel_pending_rows(session, rows, reason=reason, actor=actor)


async def cancel_inactive_pending(
    *, instance_id: str | None = None
) -> list[dict[str, Any]]:
    """巡检兜底：实例/用户/实盘授权/账号已失效时取消 PENDING（INV-82-12）。

    事件驱动（stop/禁用/切换）已即时取消；本函数覆盖停机期间的状态变化与
    重启后的遗留记录，避免旧权限下挂起的意图在实例重新启动后被执行。

    W-MA-A：账号非 active 但 retained（仍有敞口）时，只保留 ``intent_hint=CLOSE``
    的减仓 PENDING；OPEN/UNKNOWN 一律取消（retained 禁止开新仓）。运行态判定
    失败时保守保留，不把“查询失败”当成账号失效。
    """
    retained_ids = await _load_retained_ids_for_pending()
    async with database.session() as session:
        # 绑定账号用于实时判定执行环境；PENDING 快照账号仅用于判断该账号是否仍可用。
        bound_account = aliased(TradeAccount)
        pending_account = aliased(TradeAccount)
        stmt = (
            select(
                StrategyPendingSignal.pending_id,
                StrategyPendingSignal.instance_id,
                StrategyPendingSignal.signal_id,
                StrategyPendingSignal.symbol,
                StrategyPendingSignal.contract,
                StrategyPendingSignal.direction,
                StrategyPendingSignal.intent_hint,
                StrategyPendingSignal.account_id,
                StrategyInstance.status.label("instance_status"),
                StrategyInstance.account_id.label("instance_account_id"),
                bound_account.environment.label("bound_environment"),
                WebUser.status.label("user_status"),
                WebUser.live_enabled.label("live_enabled"),
                pending_account.is_active.label("account_active"),
            )
            .join(
                StrategyInstance,
                StrategyInstance.instance_id == StrategyPendingSignal.instance_id,
            )
            .outerjoin(WebUser, WebUser.id == StrategyInstance.owner_id)
            .outerjoin(bound_account, bound_account.id == StrategyInstance.account_id)
            .outerjoin(
                pending_account, pending_account.id == StrategyPendingSignal.account_id
            )
            .where(StrategyPendingSignal.status.in_(ACTIVE_PENDING_STATUSES))
        )
        if instance_id is not None:
            stmt = stmt.where(StrategyPendingSignal.instance_id == instance_id)
        rows = (await session.execute(stmt)).all()

        cancelled: list[dict[str, Any]] = []
        for row in rows:
            reason = _inactive_reason(row, retained_ids=retained_ids)
            if reason is None:
                continue
            cancelled.extend(
                await _cancel_pending_rows(session, [row], reason=reason, actor="system")
            )
    return cancelled


async def _load_retained_ids_for_pending() -> set[int] | None:
    """巡检用 retained 集合；判定失败返回 None（保守保留非 active 账号意图）。"""
    from .account_runtime import AccountRuntimeRegistry  # noqa: PLC0415 - 防循环导入

    try:
        snapshot = await AccountRuntimeRegistry().snapshot()
    except Exception as exc:  # noqa: BLE001 - 判定失败不得误取消 PENDING
        logger.warning("PENDING 巡检读取 retained 集合失败，按保守保留处理：%s", exc)
        return None
    if not snapshot.accounts_available:
        return None
    return set(snapshot.retained_ids)


def _inactive_reason(row: Any, *, retained_ids: set[int] | None = None) -> str | None:
    """判定 PENDING 所属实例/用户/账号是否已失效；返回取消原因或 None。

    B-016：执行环境按实例绑定账号实时重算（不信任实例上的快照）；无绑定/
    账号缺失按 LIVE fail-closed（INV-16-5/INV-16-9）。

    W-MA-A：``retained_ids`` 为 None 表示运行态判定不可用——非 active 账号
    保守保留（OPEN 意图也会因账号不再 active 而无法报单，不会造成新敞口）。
    """
    if str(row.instance_status).upper() not in ONLINE_INSTANCE_STATUSES:
        return CANCEL_INSTANCE_STOPPED
    if row.user_status is not None and str(row.user_status) == "disabled":
        return CANCEL_USER_DISABLED
    if row.account_id is None:
        # PENDING 快照账号缺失（历史行/删除账号）不得再执行。
        return CANCEL_ACCOUNT_MISSING
    if row.instance_account_id is None:
        # 实例已无启动绑定账号（账号被删除后 FK SET NULL）→ 只能停止执行。
        return CANCEL_ACCOUNT_MISSING
    if (
        effective_environment(row.bound_environment) == "LIVE"
        and not bool(row.live_enabled)
    ):
        return CANCEL_LIVE_DISABLED
    if bool(row.account_active):
        return None
    if retained_ids is None:
        return None
    if int(row.account_id) in retained_ids:
        # retained 只允许减仓意图；OPEN/UNKNOWN 不得继续执行。
        if str(row.intent_hint or "").strip().upper() != "CLOSE":
            return CANCEL_ACCOUNT_RETAINED_OPEN
        return None
    return CANCEL_ACCOUNT_INACTIVE


__all__ = [
    "ACTIVE_PENDING_STATUSES",
    "CANCEL_ACCOUNT_INACTIVE",
    "CANCEL_ACCOUNT_MISSING",
    "CANCEL_ACCOUNT_RETAINED_OPEN",
    "CANCEL_INSTANCE_STOPPED",
    "CANCEL_LIVE_DISABLED",
    "CANCEL_USER_DISABLED",
    "DRAINING_STATUS",
    "ONLINE_INSTANCE_STATUSES",
    "RISK_PENDING_ACCOUNT_ISOLATED",
    "RISK_PENDING_CANCELLED",
    "RISK_PENDING_EXPIRED",
    "RISK_PENDING_MERGED",
    "RISK_PENDING_STORE_UNAVAILABLE",
    "RISK_PENDING_SUPERSEDED",
    "TRANSITION_STATUSES",
    "apply_pending_ops",
    "cancel_inactive_pending",
    "cancel_open_pending_for_account",
    "cancel_open_pending_for_account_in_session",
    "cancel_pending_for_account_in_session",
    "cancel_pending_for_instance",
    "cancel_pending_for_instance_in_session",
    "cancel_pending_for_owner",
    "create_pending",
    "expire_pending",
    "load_instrument_gap_limits",
    "load_pending_for_instance",
    "mark_pending_executed",
    "normalize_snapshot",
    "pending_row_to_payload",
]
