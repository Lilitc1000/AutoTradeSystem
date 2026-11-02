"""换月事件与主连信号复权。

L7/L8 的关系（TDX）：
- 换月前：L8=旧主力，L7=接下来的新主力；
- 换月后：L8=新主力，L7=刚退下来的旧主力。

因此 L7/L8 在换月后同一根 bar 的价格，可以分别作为旧/新主力
的成交价，用于模拟“平旧开新”；同时用两者价差对 L8 做后复权，
让指标序列不把合约价差当成行情跳空。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from ...common.errors import ValidationError
from ...common.types import Price
from ..infrastructure.contract_chain import MainContractMap
from .dtos import Bar


@dataclass(frozen=True)
class RollEvent:
    symbol: str
    ts: datetime
    old_contract: str
    new_contract: str
    old_price: Decimal
    new_price: Decimal
    source: str = "l7_l8"
    verified: bool = False
    validation: str = ""
    mapping_override: str = ""

    @property
    def gap(self) -> Decimal:
        return self.new_price - self.old_price

    @classmethod
    def from_dict(cls, symbol: str, raw: dict[str, object]) -> RollEvent:
        try:
            return cls(
                symbol=symbol,
                ts=datetime.fromisoformat(str(raw["ts"])),
                old_contract=str(raw["old_contract"]),
                new_contract=str(raw["new_contract"]),
                old_price=Decimal(str(raw["old_price"])),
                new_price=Decimal(str(raw["new_price"])),
                source=str(raw.get("source", "l7_l8")),
                verified=bool(raw.get("verified", False)),
                validation=str(raw.get("validation", "")),
                mapping_override=str(raw.get("mapping_override", "")),
            )
        except (KeyError, ValueError, ArithmeticError) as exc:
            raise ValidationError(f"换月事件格式错误 {symbol}: {exc}") from exc


class RollBook:
    """symbol → 按时间升序的换月事件。"""

    def __init__(self, events: dict[str, list[RollEvent]]) -> None:
        self._events = {
            symbol: sorted(rows, key=lambda item: item.ts)
            for symbol, rows in events.items()
            if rows
        }

    @classmethod
    def load(cls, path: str | Path) -> RollBook:
        file = Path(path)
        if not file.exists():
            return cls({})
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValidationError(f"换月事件读取失败：{exc}") from exc
        if not isinstance(raw, dict):
            raise ValidationError("换月事件必须是 {symbol: [event...]}")
        events: dict[str, list[RollEvent]] = {}
        for symbol, rows in raw.items():
            if not isinstance(rows, list):
                continue
            events[str(symbol)] = [
                RollEvent.from_dict(str(symbol), row) for row in rows if isinstance(row, dict)
            ]
        return cls(events)

    def events(self, symbol: str) -> list[RollEvent]:
        return list(self._events.get(symbol, []))

    def symbols(self) -> list[str]:
        return sorted(self._events)

    def at(self, ts: datetime) -> list[RollEvent]:
        return [event for rows in self._events.values() for event in rows if event.ts == ts]

    def stats(self, symbols: list[str] | None = None) -> dict[str, int]:
        rows = [
            event
            for symbol in (symbols or self.symbols())
            for event in self._events.get(symbol, [])
        ]
        verified = sum(1 for event in rows if event.verified)
        return {
            "roll_count": len(rows),
            "roll_verified": verified,
            "roll_unverified": len(rows) - verified,
            "roll_tdx": sum(1 for event in rows if event.source != "tqsdk"),
            "roll_tqsdk": sum(1 for event in rows if event.source == "tqsdk"),
            "roll_mapping_exceptions": sum(
                1 for event in rows if event.mapping_override
            ),
        }

    def apply_contracts(self, bars: list[Bar], contract_map: MainContractMap) -> list[Bar]:
        """按合约映射给真实成交序列打上旧/新合约标签。"""
        return contract_map.apply_to_bars(bars)

    def adjust_bars(
        self,
        bars: list[Bar],
        *,
        mode: str = "difference",
    ) -> list[Bar]:
        """对信号序列做后复权（最新段保持真实价格）。

        difference: 历史价格 += 后续所有换月 gap；
        ratio: 历史价格 *= 后续所有换月 new/old。
        """
        if mode not in {"difference", "ratio", "none"}:
            raise ValidationError("roll_adjust 必须是 difference/ratio/none")
        events = self._events.get(bars[0].symbol if bars else "", [])
        if not events or mode == "none":
            return list(bars)
        adjusted: list[Bar] = []
        for bar in bars:
            later = [event for event in events if event.ts > bar.ts]
            if not later:
                adjusted.append(bar)
                continue
            if mode == "difference":
                offset = sum((event.gap for event in later), Decimal("0"))
                adjusted.append(
                    replace(
                        bar,
                        open=Price(Decimal(bar.open) + offset),
                        high=Price(Decimal(bar.high) + offset),
                        low=Price(Decimal(bar.low) + offset),
                        close=Price(Decimal(bar.close) + offset),
                    )
                )
            else:
                factor = Decimal("1")
                for event in later:
                    if event.old_price != 0:
                        factor *= event.new_price / event.old_price
                adjusted.append(
                    replace(
                        bar,
                        open=Price(Decimal(bar.open) * factor),
                        high=Price(Decimal(bar.high) * factor),
                        low=Price(Decimal(bar.low) * factor),
                        close=Price(Decimal(bar.close) * factor),
                    )
                )
        return adjusted


__all__ = ["RollBook", "RollEvent"]
