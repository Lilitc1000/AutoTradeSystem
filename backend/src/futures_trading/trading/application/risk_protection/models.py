"""保护单模型/常量/校验纯函数（G-01-E3-C1）。

保护单的枚举、快照门槛常量、``ProtectiveError`` 与不依赖数据库的视图、
tick/触发价校验都收在此模块；查询/写库由 ``query`` 及后续 ``create`` /
``edit`` / ``trigger`` 等模块完成。本模块只依赖 common 与 ORM 行类型。
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from futures_trading.common.risk_severity import RiskSeverity

from ....common.errors import ValidationError
from ....common.instrument_registry import get_instrument
from ...infrastructure.persistence.models import ProtectiveOrder

KINDS = ("STOP_LOSS", "TAKE_PROFIT")
STATUSES = ("ARMED", "TRIGGERED", "EXECUTING", "FILLED", "CANCELLED", "REJECTED")
TRAILING_MODES = ("NONE", "TICKS", "PERCENT", "ATR")
ACTIVE_STATUSES = ("ARMED", "TRIGGERED", "EXECUTING")

# 柜台持仓快照 TTL/新鲜度阈值：与 manual_order 的平仓校验保持一致（W2-13）。
BROKER_SNAPSHOT_MAX_AGE_SECONDS = 180.0
BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS = 5.0
# 快照状态（与 lock_guard/manual_order 同义）；ok 之外一律 fail-closed。
SNAPSHOT_OK = "ok"
SNAPSHOT_MISSING = "missing"
SNAPSHOT_UNRELIABLE = "unreliable"
SNAPSHOT_STALE = "stale"

# CTP-E：保护单页只读展示的“最近 CRITICAL”事件来源。查询按 risk_events.rule 前缀
# + severity=CRITICAL + detail.protective_id，取每张保护单最近一条（不判断是否恢复，
# 也不改变保护单状态机）。PROTECTIVE_* 前缀覆盖 TD/行情不可用与回退拒绝。
PROTECTIVE_RISK_RULE_PREFIX = "PROTECTIVE"
PROTECTIVE_RISK_SEVERITY = RiskSeverity.CRITICAL

# 柜台持仓归零 sweep 的新单宽限：成交后 CTP 持仓查询可能尚未反映新开仓，
# 此时旧 flat 快照会与 FillWriter 刚创建的保护单并发。刚创建（created_at
# 晚于 now - MIN_AGE）的 ARMED 一律保持，等下一轮成功快照再判断；对所有
# 来源一致，不按 instance_id 区分。
PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS = 30.0


class ProtectiveError(Exception):
    """保护单业务错误（带 HTTP 状态码与稳定错误码）。

    路由层映射为 ``{"detail": {"code", "message", "context"}}``（契约 §8.1.1）；
    与 ``KeyError``（404 不存在/越权）和 ``ValidationError``（旧 422 字符串）区分。
    """

    def __init__(
        self, status_code: int, code: str, message: str, **context: Any
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = context


def _fmt(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _ensure_not_strategy_managed(
    rows: list[ProtectiveOrder], **context: Any
) -> None:
    """C08/C09：策略维护的保护单（``instance_id`` 非空）不允许人工改价。

    策略维护单的价格由策略代码（成交后 ``upsert_bracket_from_fill`` /
    策略自身重算）推进，人工改价会与策略下一次重算冲突。人工 API 一律
    走本检查；策略内部更新必须走专用函数
    :func:`update_strategy_protective_order`，不存在布尔放行旁路。
    """
    managed = [row for row in rows if row.instance_id]
    if managed:
        raise ProtectiveError(
            409,
            "PROTECTIVE_STRATEGY_MANAGED",
            "该保护单由策略维护，价格由策略自动更新，不接受人工修改",
            instance_ids=sorted({str(row.instance_id) for row in managed}),
            **context,
        )


def _view(
    row: ProtectiveOrder, *, risk: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """保护单响应视图。

    ``risk`` 仅由列表接口批量注入（每张单最近一条 CRITICAL 风险事件）；单条操作
    路径不查询，保持 ``None``，不额外增加写路径延迟。只读展示，不参与状态机。
    """
    return {
        "id": row.id,
        "protective_id": row.protective_id,
        "owner_id": row.owner_id,
        "account_id": row.account_id,
        "instance_id": row.instance_id,
        "parent_order_id": row.parent_order_id,
        # 换月迁移标记（设计 §8/§14.4）：新单记录计划与旧保护单，普通单均为 None。
        "roll_plan_id": row.roll_plan_id,
        "roll_source_protective_id": row.roll_source_protective_id,
        "contract": row.contract,
        "symbol": row.symbol,
        "position_direction": row.position_direction,
        "kind": row.kind,
        "trigger_price": _fmt(row.trigger_price),
        "trigger_when": row.trigger_when,
        "quantity": _fmt(row.quantity),
        "trailing_mode": row.trailing_mode,
        "trail_distance": _fmt(row.trail_distance),
        "trail_reference": _fmt(row.trail_reference),
        "oco_group": row.oco_group,
        "status": row.status,
        "created_by": row.created_by,
        "triggered_at": row.triggered_at.isoformat() if row.triggered_at else None,
        # CTP-D：触发成功时的行情来源/报价时间（未触发为 None）。
        "trigger_quote_source": row.trigger_quote_source,
        "trigger_quote_ts": (
            row.trigger_quote_ts.isoformat() if row.trigger_quote_ts else None
        ),
        # CTP-E：最近一条 CRITICAL 风险事件（TD/行情不可用等）；无则全为 None。
        "last_risk_rule": risk["rule"] if risk else None,
        "last_risk_severity": risk["severity"] if risk else None,
        "last_risk_detail": risk["detail"] if risk else None,
        "last_risk_at": risk["created_at"] if risk else None,
        "executed_order_id": row.executed_order_id,
        "error": row.error,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _trigger_when(position_direction: str, kind: str) -> str:
    if position_direction == "LONG":
        return "LTE" if kind == "STOP_LOSS" else "GTE"
    return "GTE" if kind == "STOP_LOSS" else "LTE"


def _validate(
    *,
    position_direction: str,
    kind: str,
    trigger_price: Decimal,
    quantity: Decimal,
    trailing_mode: str,
    trail_distance: Decimal | None,
) -> None:
    if position_direction not in {"LONG", "SHORT"}:
        raise ValidationError("position_direction 必须是 LONG/SHORT")
    if kind not in KINDS:
        raise ValidationError(f"kind 必须是 {KINDS}")
    if trigger_price <= 0:
        raise ValidationError("trigger_price 必须为正")
    if quantity <= 0:
        raise ValidationError("quantity 必须为正")
    if trailing_mode not in TRAILING_MODES:
        raise ValidationError(f"trailing_mode 必须是 {TRAILING_MODES}")
    if trailing_mode != "NONE" and kind != "STOP_LOSS":
        raise ValidationError("移动止损只能用于 STOP_LOSS")
    if trailing_mode == "ATR":
        raise ValidationError("ATR 移动止损暂未实现，请使用 TICKS/PERCENT")
    if trailing_mode != "NONE" and (trail_distance is None or trail_distance <= 0):
        raise ValidationError("启用移动止损时 trail_distance 必须为正")


def _normalize_contract(contract: str) -> str:
    """合约归一化：tq_stream 形如 ``SHFE.rb2701``，柜台/订单只认 ``rb2701``。"""
    value = str(contract).strip()
    return value.split(".")[-1] if "." in value else value


def _tick_size(symbol: str) -> Decimal:
    """品种最小变动价位；注册表缺失时 422（不允许用 1 蒙混过关）。"""
    try:
        instrument = get_instrument(symbol)
    except KeyError as exc:
        raise ProtectiveError(
            422, "INSTRUMENT_UNKNOWN", f"品种 {symbol} 缺少合约元数据，无法校验触发价"
        ) from exc
    return Decimal(str(instrument.tick_size))


def _check_tick_alignment(trigger_price: Decimal, tick_size: Decimal) -> None:
    """触发价必须落在 tick_size 整数倍上（W12-B1-C07，422）。"""
    if tick_size <= 0:
        raise ProtectiveError(422, "INSTRUMENT_UNKNOWN", "tick_size 非法，无法校验触发价")
    ticks = trigger_price / tick_size
    if ticks != ticks.to_integral_value():
        raise ProtectiveError(
            422,
            "PRICE_NOT_ALIGNED_TICK",
            f"触发价 {trigger_price} 未按最小变动价位 {tick_size} 对齐",
            trigger_price=str(trigger_price),
            tick_size=str(tick_size),
        )


def _check_trigger_range(
    *,
    position_direction: str,
    kind: str,
    trigger_price: Decimal,
    avg_price: Decimal,
    tick_size: Decimal,
) -> None:
    """触发价相对持仓均价的边界（W12-B1-C07，422）。

    多头：止损 ≤ 均价−1 tick；止盈 ≥ 均价+1 tick。空头反向。
    边界严格按“1 tick”计算，恰好等于均价 ± 1 tick 视为合法。
    """
    lower = avg_price - tick_size
    upper = avg_price + tick_size
    if position_direction == "LONG":
        invalid = (
            kind == "STOP_LOSS" and trigger_price > lower
        ) or (kind == "TAKE_PROFIT" and trigger_price < upper)
    else:
        invalid = (
            kind == "STOP_LOSS" and trigger_price < upper
        ) or (kind == "TAKE_PROFIT" and trigger_price > lower)
    if invalid:
        relation = "≤ 均价−1tick" if kind == "STOP_LOSS" else "≥ 均价+1tick"
        if position_direction == "SHORT":
            relation = "≥ 均价+1tick" if kind == "STOP_LOSS" else "≤ 均价−1tick"
        raise ProtectiveError(
            422,
            "TRIGGER_PRICE_OUT_OF_RANGE",
            (
                f"{'多头' if position_direction == 'LONG' else '空头'}"
                f"{'止损' if kind == 'STOP_LOSS' else '止盈'}触发价必须{relation}"
                f"（均价 {avg_price}，tick {tick_size}）"
            ),
            trigger_price=str(trigger_price),
            avg_price=str(avg_price),
            tick_size=str(tick_size),
        )
