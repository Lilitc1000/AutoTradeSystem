"""慢执行 pending 状态机（批次 3 A2c）。

职责：当 ``signal_interval < execution_interval`` 时，signal bar 只登记
pending intent，不直接报单；下一根 execution bar **open** 时由运行时用
截至该 open 已收盘的信号数据重确认，再按 open 成交。

边界（设计页 §17 / INV-B3-20～28）：
- 键唯一：``(instance_id, symbol, rule_id)`` 任一时刻至多一个非终态
  pending；同向新信号覆盖旧 pending（``SUPERSEDED``），反向新信号撤销旧
  pending（``CANCELLED_REVERSE``），**不排队、不重试**。
- 状态显式：``PENDING → CONFIRMED → FILLED`` 与 ``INVALIDATED`` /
  ``EXPIRED`` / ``SUPERSEDED`` / ``CANCELLED_REVERSE`` / ``CANCELLED_ROLL``
  / ``RISK_REJECTED`` / ``REJECTED`` 全部可观测；终态不可再变更。
- 本模块只做状态/唯一键/审计/统计，不依赖引擎、broker 或行情读取；重确认
  规则与成交由 runtime 负责，禁止反向 import infrastructure。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from ...domain.model.signal import Signal

# ---- 状态（对外错误/统计统一使用这些字符串，不得与原因码混用）----
PENDING = "PENDING"
CONFIRMED = "CONFIRMED"
FILLED = "FILLED"
INVALIDATED = "INVALIDATED"
EXPIRED = "EXPIRED"
SUPERSEDED = "SUPERSEDED"
CANCELLED_REVERSE = "CANCELLED_REVERSE"
CANCELLED_ROLL = "CANCELLED_ROLL"
RISK_REJECTED = "RISK_REJECTED"
REJECTED = "REJECTED"
SKIPPED = "SKIPPED"

# ---- 原因码（设计 §17.4；与状态分开）----
REASON_INVALIDATED = "SIGNAL_INVALIDATED"
REASON_EXPIRED = "SIGNAL_EXPIRED"
REASON_CANCELLED_ROLL = "CANCELLED_BY_ROLL"
REASON_SUPERSEDED = "SUPERSEDED_BY_NEW_SIGNAL"
REASON_CANCELLED_REVERSE = "CANCELLED_BY_REVERSE_SIGNAL"

TERMINAL_STATUSES = frozenset(
    {
        FILLED,
        INVALIDATED,
        EXPIRED,
        SUPERSEDED,
        CANCELLED_REVERSE,
        CANCELLED_ROLL,
        RISK_REJECTED,
        REJECTED,
        SKIPPED,
    }
)
ACTIVE_STATUSES = frozenset({PENDING, CONFIRMED})

# 扫描响应/证据使用的固定统计键（全部小写，缺省 0，便于逐字符串复现）。
PENDING_STAT_KEYS = (
    "created",
    "pending",
    "confirmed",
    "filled",
    "executed",
    "invalidated",
    "expired",
    "superseded",
    "cancelled_reverse",
    "cancelled_roll",
    "risk_rejected",
    "rejected",
    "skipped",
    "cancelled",
    "replaced",
)

# 单候选只有内置 TREND_ATR，本批不接入用户/IR 规则。
DEFAULT_RULE_ID = "trend_atr"


def empty_pending_stats() -> dict[str, int]:
    """返回全零统计（快执行/无 pending 时也保持响应字段稳定）。"""
    return {key: 0 for key in PENDING_STAT_KEYS}


@dataclass(frozen=True)
class SignalIntent:
    """尚未到决策时点的 signal 意图（runtime 在 execution open 前入册）。

    事件轴按 bar 收盘推进，execution bar 的决策发生在该 bar 收盘事件；
    若 signal 在 execution open 之后才收盘，它只能影响后续 execution bar，
    不能倒回去覆盖 open 时点已存在的 pending。runtime 用本对象按
    ``created_ts <= exec_bar.ts`` 延迟入册，避免未来信号提前覆盖。
    """

    signal: Signal
    intent: str
    created_ts: datetime
    created_bar_ts: datetime
    signal_interval_minutes: int
    contract: str = ""


@dataclass
class PendingIntent:
    """一个慢执行意图（signal bar 登记，execution open 决策）。"""

    signal: Signal
    rule_id: str
    intent: str  # OPEN / CLOSE
    created_ts: datetime  # signal bar 收盘时间
    created_bar_ts: datetime  # signal bar 起点（审计）
    signal_interval_minutes: int
    contract: str = ""
    status: str = PENDING
    reason: str | None = None
    decision_bar_ts: datetime | None = None
    confirmation_input_ts: datetime | None = None
    exec_bar_open: Decimal | None = None
    fill_ts: datetime | None = None
    fill_price: Decimal | None = None
    replaced_by_signal_id: str | None = None
    order_ids: tuple[str, ...] = ()
    reached_confirmation: bool = False

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.signal.instance_id, self.signal.symbol, self.rule_id)

    @property
    def signal_id(self) -> str:
        return self.signal.signal_id

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def audit_row(self) -> dict[str, Any]:
        """逐笔审计行（E12-3-02 / §17.9 要求字段；Decimal 转字符串）。"""
        return {
            "pending_key": "|".join(self.key),
            "signal_id": self.signal_id,
            "instance_id": self.signal.instance_id,
            "symbol": self.signal.symbol,
            "rule_id": self.rule_id,
            "direction": self.signal.direction.value,
            "intent": self.intent,
            "created_ts": _iso(self.created_ts),
            "created_bar_ts": _iso(self.created_bar_ts),
            "signal_interval_minutes": self.signal_interval_minutes,
            "decision_bar_ts": _iso(self.decision_bar_ts),
            "confirmation_input_ts": _iso(self.confirmation_input_ts),
            "exec_bar_open": _decimal(self.exec_bar_open),
            "fill_ts": _iso(self.fill_ts),
            "fill_price": _decimal(self.fill_price),
            "status": self.status,
            "reason": self.reason,
            "replaced_by_signal_id": self.replaced_by_signal_id,
            "order_ids": list(self.order_ids),
        }


class PendingBook:
    """pending 唯一键 + 状态机 + 审计（无 IO，不依赖引擎）。"""

    def __init__(self) -> None:
        self._active: dict[tuple[str, str, str], PendingIntent] = {}
        self._records: list[PendingIntent] = []

    # ---- 查询 ----
    def has_any(self) -> bool:
        return bool(self._active)

    def active(self) -> list[PendingIntent]:
        return list(self._active.values())

    def active_for(self, symbol: str) -> list[PendingIntent]:
        return [
            pending
            for pending in self._active.values()
            if pending.signal.symbol == symbol
        ]

    def confirmed_for(self, symbol: str) -> list[PendingIntent]:
        return [
            pending
            for pending in self._active.values()
            if pending.signal.symbol == symbol and pending.status == CONFIRMED
        ]

    def get(
        self, instance_id: str, symbol: str, rule_id: str = DEFAULT_RULE_ID
    ) -> PendingIntent | None:
        return self._active.get((instance_id, symbol, rule_id))

    def records(self) -> list[PendingIntent]:
        return list(self._records)

    def audit_rows(self) -> list[dict[str, Any]]:
        return [pending.audit_row() for pending in self._records]

    def stats(self) -> dict[str, int]:
        """按终态/过程统计；与 ``audit_rows`` 一一对应、可复核。"""
        stats = empty_pending_stats()
        stats["created"] = len(self._records)
        stats["pending"] = len(self._active)
        counts: dict[str, int] = {}
        for pending in self._records:
            counts[pending.status] = counts.get(pending.status, 0) + 1
            if pending.reached_confirmation:
                stats["confirmed"] += 1
        stats["filled"] = counts.get(FILLED, 0)
        stats["executed"] = stats["filled"]
        stats["invalidated"] = counts.get(INVALIDATED, 0)
        stats["expired"] = counts.get(EXPIRED, 0)
        stats["superseded"] = counts.get(SUPERSEDED, 0)
        stats["cancelled_reverse"] = counts.get(CANCELLED_REVERSE, 0)
        stats["cancelled_roll"] = counts.get(CANCELLED_ROLL, 0)
        stats["risk_rejected"] = counts.get(RISK_REJECTED, 0)
        stats["rejected"] = counts.get(REJECTED, 0)
        stats["skipped"] = counts.get(SKIPPED, 0)
        stats["cancelled"] = (
            stats["superseded"]
            + stats["cancelled_reverse"]
            + stats["cancelled_roll"]
        )
        stats["replaced"] = stats["superseded"] + stats["cancelled_reverse"]
        return stats

    # ---- 状态迁移 ----
    def register(
        self,
        signal: Signal,
        *,
        rule_id: str = DEFAULT_RULE_ID,
        intent: str,
        created_ts: datetime,
        created_bar_ts: datetime,
        signal_interval_minutes: int,
        contract: str = "",
    ) -> PendingIntent:
        """登记新 pending；同键已有非终态时按方向覆盖/撤销，不排队。"""
        key = (signal.instance_id, signal.symbol, rule_id)
        previous = self._active.get(key)
        if previous is not None:
            if previous.signal.direction is signal.direction:
                self.finish(
                    previous,
                    SUPERSEDED,
                    REASON_SUPERSEDED,
                    replaced_by_signal_id=signal.signal_id,
                )
            else:
                self.finish(
                    previous,
                    CANCELLED_REVERSE,
                    REASON_CANCELLED_REVERSE,
                    replaced_by_signal_id=signal.signal_id,
                )
        pending = PendingIntent(
            signal=signal,
            rule_id=rule_id,
            intent=intent,
            created_ts=created_ts,
            created_bar_ts=created_bar_ts,
            signal_interval_minutes=signal_interval_minutes,
            contract=contract,
        )
        self._active[key] = pending
        self._records.append(pending)
        return pending

    def confirm(
        self,
        pending: PendingIntent,
        *,
        decision_bar_ts: datetime,
        confirmation_input_ts: datetime | None,
        exec_bar_open: Decimal,
    ) -> PendingIntent:
        """PENDING → CONFIRMED；重复调用幂等返回当前状态。"""
        if pending.status != PENDING:
            return pending
        pending.status = CONFIRMED
        pending.reached_confirmation = True
        pending.decision_bar_ts = decision_bar_ts
        pending.confirmation_input_ts = confirmation_input_ts
        pending.exec_bar_open = exec_bar_open
        return pending

    def finish(
        self,
        pending: PendingIntent,
        status: str,
        reason: str,
        *,
        fill_ts: datetime | None = None,
        fill_price: Decimal | None = None,
        replaced_by_signal_id: str | None = None,
        order_ids: tuple[str, ...] | None = None,
    ) -> PendingIntent:
        """写入终态；终态不可再变更（幂等返回原状态）。"""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"非法 pending 终态：{status}")
        if pending.is_terminal:
            return pending
        pending.status = status
        pending.reason = reason
        if fill_ts is not None:
            pending.fill_ts = fill_ts
        if fill_price is not None:
            pending.fill_price = fill_price
        if replaced_by_signal_id is not None:
            pending.replaced_by_signal_id = replaced_by_signal_id
        if order_ids is not None:
            pending.order_ids = order_ids
        if self._active.get(pending.key) is pending:
            del self._active[pending.key]
        return pending

    def cancel_roll(self, symbol: str, reason: str = REASON_CANCELLED_ROLL) -> int:
        """换月先于确认：撤销该品种所有非终态 pending（不跨合约重映射）。"""
        count = 0
        for pending in self.active_for(symbol):
            self.finish(pending, CANCELLED_ROLL, reason)
            count += 1
        return count

    def expire_all(self, reason: str = REASON_EXPIRED) -> int:
        """区间结束/数据缺口：不跨多根重试，全部记 EXPIRED。"""
        count = 0
        for pending in self.active():
            self.finish(pending, EXPIRED, reason)
            count += 1
        return count


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _decimal(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


__all__ = [
    "ACTIVE_STATUSES",
    "CANCELLED_REVERSE",
    "CANCELLED_ROLL",
    "CONFIRMED",
    "DEFAULT_RULE_ID",
    "EXPIRED",
    "FILLED",
    "INVALIDATED",
    "PENDING",
    "PENDING_STAT_KEYS",
    "PendingBook",
    "PendingIntent",
    "SignalIntent",
    "REASON_CANCELLED_REVERSE",
    "REASON_CANCELLED_ROLL",
    "REASON_EXPIRED",
    "REASON_INVALIDATED",
    "REASON_SUPERSEDED",
    "REJECTED",
    "RISK_REJECTED",
    "SKIPPED",
    "SUPERSEDED",
    "TERMINAL_STATUSES",
    "empty_pending_stats",
]
