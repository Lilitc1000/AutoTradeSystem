"""滚动名单/品种元数据的 SDK 只读视图（由 ``strategy_sdk`` 公开 re-export）。

用户代码仍只从 ``futures_trading.strategy_sdk`` 导入；本模块拆分只为控制
``strategy_sdk.py`` 单文件长度，不新增公开入口。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from .common.errors import ValidationError


@dataclass(frozen=True)
class MembershipView:
    """滚动名单只读视图：当前生效/仅平仓/预置待生效 + 全局阻断标记。

    static 计划下 ``active``=实例订阅集合、``exit_only/staged=∅``、
    ``entry_blocked=False``、``effective_trading_day=None``；auto 计划由父进程
    按冻结的 membership state 注入。SDK 只读，不暴露 DB/日历/文件。
    """

    active: frozenset[str] = frozenset()
    exit_only: frozenset[str] = frozenset()
    staged: frozenset[str] = frozenset()
    entry_blocked: bool = False
    effective_trading_day: date | None = None

    def __post_init__(self) -> None:
        for name in ("active", "exit_only", "staged"):
            value = getattr(self, name)
            object.__setattr__(self, name, frozenset(str(item) for item in (value or ())))
        object.__setattr__(self, "entry_blocked", bool(self.entry_blocked))
        value = self.effective_trading_day
        if isinstance(value, str):
            object.__setattr__(self, "effective_trading_day", date.fromisoformat(value) if value else None)
        elif value is not None and not isinstance(value, date):
            raise ValidationError("effective_trading_day 必须是 date 或 ISO 日期字符串")

    def to_payload(self) -> dict[str, object]:
        """worker/父进程协议用的 JSON 安全摘要（只读快照）。"""
        return {
            "active": sorted(self.active),
            "exit_only": sorted(self.exit_only),
            "staged": sorted(self.staged),
            "entry_blocked": bool(self.entry_blocked),
            "effective_trading_day": (
                self.effective_trading_day.isoformat() if self.effective_trading_day is not None else None
            ),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], *, fallback_active: Sequence[str] = ()) -> MembershipView:
        """从父进程 payload 解析；缺 active 时使用 fallback（static 默认=订阅集合）。"""
        if not isinstance(payload, Mapping):
            return cls(active=frozenset(fallback_active))
        raw_active = payload.get("active")
        if raw_active is None:
            active = frozenset(fallback_active)
        elif isinstance(raw_active, (list, tuple, set, frozenset)):
            active = frozenset(str(item) for item in raw_active)
        else:
            active = frozenset()

        def _set(name: str) -> frozenset[str]:
            value = payload.get(name)
            if not isinstance(value, (list, tuple, set, frozenset)):
                return frozenset()
            return frozenset(str(item) for item in value)

        raw_day = payload.get("effective_trading_day")
        day: date | None = None
        if isinstance(raw_day, date) and not isinstance(raw_day, datetime):
            day = raw_day
        elif isinstance(raw_day, str) and raw_day:
            day = date.fromisoformat(raw_day)
        return cls(
            active=active,
            exit_only=_set("exit_only"),
            staged=_set("staged"),
            entry_blocked=bool(payload.get("entry_blocked", False)),
            effective_trading_day=day,
        )


@dataclass(frozen=True)
class InstrumentView:
    """SDK 只读品种元数据（不可变；金额/乘数用 Decimal，不用 float）。"""

    symbol: str
    name: str
    exchange: str
    multiplier: Decimal
    tick_size: Decimal
    margin_rate: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", str(self.symbol))
        object.__setattr__(self, "name", str(self.name))
        exchange = self.exchange
        object.__setattr__(self, "exchange", exchange.value if hasattr(exchange, "value") else str(exchange))
        for name in ("multiplier", "tick_size", "margin_rate"):
            value = getattr(self, name)
            if isinstance(value, bool):
                raise ValidationError(f"instrument.{name} 不能是 bool")
            try:
                parsed = value if isinstance(value, Decimal) else Decimal(str(value))
            except (ArithmeticError, ValueError) as exc:
                raise ValidationError(f"instrument.{name} 不是合法十进制数") from exc
            if not parsed.is_finite():
                raise ValidationError(f"instrument.{name} 必须是有限数")
            object.__setattr__(self, name, parsed)

    def to_payload(self) -> dict[str, str]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "exchange": self.exchange,
            "multiplier": str(self.multiplier),
            "tick_size": str(self.tick_size),
            "margin_rate": str(self.margin_rate),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> InstrumentView:
        return cls(
            symbol=str(payload["symbol"]),
            name=str(payload.get("name") or payload["symbol"]),
            exchange=str(payload.get("exchange") or ""),
            multiplier=payload["multiplier"],
            tick_size=payload["tick_size"],
            margin_rate=payload["margin_rate"],
        )


__all__ = ["InstrumentView", "MembershipView"]
