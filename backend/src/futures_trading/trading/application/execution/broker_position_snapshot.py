"""柜台持仓快照读取（W2-13 / F-10）：Redis 快照校验与归一化。

trade_gateway 周期写入 ``trade:broker_positions:<account_id>``，后台 API/任务
服务**不直连 CTP**（避免第二个交易会话）。快照必须同时满足：

- ``ok=true`` 且 ``checked_at`` 可解析、未过期（180s）、不在未来；
- 账号级 ``trade:reconcile:<account_id>`` 当前 ``ok=true``（旧快照在 180s 内
  继续放行会造成 fail-open 窗口）。

任一条件不满足都返回非 ``ok`` 状态，调用方必须 fail-closed，不得回退本地
trades 估算可平量。本模块是 ``manual_order`` 与 F-10 任务服务的唯一实现，
避免两套快照校验规则漂移。

RC-G1 起同时映射柜台持仓均价（Q-R9：``OpenPrice`` 优先、``PositionPrice``
兜底，今昨按数量加权由调用方完成）；缺失保持 ``None``，供换月识别系统外仓
成本，不得用结算价代替。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ....common.settings import settings
from .lock_guard import SNAPSHOT_MISSING, SNAPSHOT_OK, SNAPSHOT_UNRELIABLE
from .projections import DerivedPosition


def _position_avg_price(row: dict[str, Any]) -> Decimal | None:
    """柜台持仓均价（Q-R9）：OpenPrice 优先、PositionPrice 兜底，不用结算价。

    字段缺失/非法/非正一律返回 None；调用方不得用 0 或结算价代替。
    """
    for key in ("OpenPrice", "PositionPrice"):
        raw = row.get(key)
        if raw in (None, ""):
            continue
        try:
            value = Decimal(str(raw))
        except (ArithmeticError, ValueError):
            continue
        if value.is_finite() and value > 0:
            return value
    return None

# W2-13：柜台持仓快照新鲜度阈值。trade_gateway 每 60s 对账写一次，
# Redis TTL 180s；超过 180s 的快照不得用于平仓决策。
BROKER_SNAPSHOT_MAX_AGE_SECONDS = 180.0
# 快照 checked_at 在未来超过该容差视为时钟异常/不可信（fail-closed）。
BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS = 30.0
SNAPSHOT_STALE = "stale"


@dataclass(frozen=True)
class BrokerPositionSnapshot:
    """柜台持仓快照读取结果（W2-13）。"""

    positions: list[DerivedPosition]
    state: str
    checked_at: datetime | None = None
    detail: str = ""


async def read_broker_positions(account_id: int | None) -> BrokerPositionSnapshot:
    """读取柜台持仓快照并校验可用性/新鲜度（W2-13）。

    快照来源是 Redis（周期对账写入，TTL 180s）。任一条件不满足都返回非
    ``ok`` 状态，调用方必须 fail-closed 拒绝平仓，不得回退本地 trades。
    """
    if account_id is None:
        return BrokerPositionSnapshot([], SNAPSHOT_MISSING, detail="未找到激活账号")
    import redis.asyncio as redis

    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        raw = await client.get(
            f"{settings.redis_key_prefix}:trade:broker_positions:{account_id}"
        )
        if not raw:
            return BrokerPositionSnapshot(
                [], SNAPSHOT_MISSING, detail="没有柜台持仓快照（同步尚未完成或已过期）"
            )
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return BrokerPositionSnapshot(
                [], SNAPSHOT_UNRELIABLE, detail="柜台持仓快照损坏"
            )
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_UNRELIABLE,
                detail=(
                    "柜台对账未通过或快照不完整"
                    f"（ok={payload.get('ok') if isinstance(payload, dict) else 'invalid'}）"
                ),
            )
        checked_raw = payload.get("checked_at")
        try:
            checked_at = datetime.fromisoformat(str(checked_raw))
        except (TypeError, ValueError):
            return BrokerPositionSnapshot(
                [], SNAPSHOT_UNRELIABLE, detail="快照缺少有效 checked_at"
            )
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - checked_at).total_seconds()
        if age > BROKER_SNAPSHOT_MAX_AGE_SECONDS:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_STALE,
                checked_at=checked_at,
                detail=f"快照已过期 {age:.0f}s（阈值 {BROKER_SNAPSHOT_MAX_AGE_SECONDS:.0f}s）",
            )
        if age < -BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_STALE,
                checked_at=checked_at,
                detail="快照时间在未来（时钟异常）",
            )
        # W2-13：快照 ok=true 只代表写入当时；若最近一次对账失败/停止，
        # trade_gateway 不会再刷新快照。必须同时确认账号级对账状态当前可用，
        # 否则旧快照会在 180s 内继续放行平仓（fail-open 窗口）。
        reconcile_raw = await client.get(
            f"{settings.redis_key_prefix}:trade:reconcile:{account_id}"
        )
        if not reconcile_raw:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_UNRELIABLE,
                checked_at=checked_at,
                detail="最近对账状态不可用（同步未完成或已过期）",
            )
        try:
            reconcile_payload = json.loads(reconcile_raw)
        except (TypeError, ValueError):
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_UNRELIABLE,
                checked_at=checked_at,
                detail="最近对账状态损坏",
            )
        if not isinstance(reconcile_payload, dict) or reconcile_payload.get("ok") is not True:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_UNRELIABLE,
                checked_at=checked_at,
                detail="柜台对账未通过，快照不可用于平仓",
            )
        out: list[DerivedPosition] = []
        for row in payload.get("positions") or []:
            quantity = Decimal(str(row.get("Position", "0") or "0"))
            if quantity <= 0:
                continue
            contract = str(row.get("InstrumentID", ""))
            symbol = "".join(ch for ch in contract if not ch.isdigit())
            direction = "SHORT" if str(row.get("PosiDirection", "2")) == "3" else "LONG"
            out.append(
                DerivedPosition(
                    instance_id="broker",
                    contract=contract,
                    symbol=symbol,
                    direction=direction,
                    quantity=quantity,
                    today_quantity=Decimal(str(row.get("TodayPosition", "0") or "0")),
                    yesterday_quantity=Decimal(str(row.get("YdPosition", "0") or "0")),
                    # Q-R9：系统外仓/价差保护单依赖柜台均价；缺失保持 None。
                    avg_price=_position_avg_price(row),
                )
            )
        return BrokerPositionSnapshot(out, SNAPSHOT_OK, checked_at=checked_at)
    except Exception as exc:  # noqa: BLE001 - Redis 异常同样 fail-closed
        return BrokerPositionSnapshot(
            [], SNAPSHOT_MISSING, detail=f"柜台持仓快照读取失败: {exc}"
        )
    finally:
        await client.aclose()


def snapshot_payload_for_audit(snapshot: BrokerPositionSnapshot) -> dict[str, Any]:
    """审计用快照摘要（不落整份持仓，只保留判定依据）。"""
    return {
        "state": snapshot.state,
        "checked_at": snapshot.checked_at.isoformat() if snapshot.checked_at is not None else None,
        "detail": snapshot.detail,
    }


__all__ = [
    "BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS",
    "BROKER_SNAPSHOT_MAX_AGE_SECONDS",
    "BrokerPositionSnapshot",
    "SNAPSHOT_MISSING",
    "SNAPSHOT_OK",
    "SNAPSHOT_STALE",
    "SNAPSHOT_UNRELIABLE",
    "read_broker_positions",
    "snapshot_payload_for_audit",
]
