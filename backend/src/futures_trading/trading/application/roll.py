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
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ...common.errors import ValidationError
from ...common.types import Price
from ..domain.model.instrument import is_contract_of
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


def _is_month_contract(symbol: str, contract: str) -> bool:
    """contract 是否为该品种的合法月份合约（rb2701 / CF701；rb9999、rbl8 否）。

    与 ``main_contract_service._belongs_to`` 同口径：前缀属于 symbol，剩余
    数字 3 位（郑商所）或 4 位（其余），且末两位月份 01-12。主连 ``9999``
    虽 ``is_contract_of`` 为真，但不是可交割月份，不能视为真实合约。
    """
    if not is_contract_of(symbol, contract):
        return False
    digits = contract.strip().lower()[len(symbol.strip()) :]
    if len(digits) not in (3, 4) or not digits.isdigit():
        return False
    return 1 <= int(digits[-2:]) <= 12


def normalize_contracts(bars_by_symbol: dict[str, list[Bar]]) -> dict[str, list[Bar]]:
    """回测内合约归一（设计 §3 / F4）：单品种单标签，禁止中途切真实合约。

    - 序列中任一 ``contract`` 不是合法月份合约（``rbl8``/``k9999``/``kq.m@``/
      空）→ 全序列统一为 ``{symbol}9999``（与 ``Instrument.contract`` 同源）；
    - 全为月份合约且只有一个值 → 保留（统一小写，避免大小写双标签）；
    - 全为月份合约但出现多个值 → ``ValidationError`` fail-closed（不跳过 bar，
      跳过会留指标缺口并掩盖数据错误）。
    """
    normalized: dict[str, list[Bar]] = {}
    for symbol, bars in bars_by_symbol.items():
        if not bars:
            normalized[symbol] = list(bars)
            continue
        contracts = {str(bar.contract or "") for bar in bars}
        months = {
            contract.lower()
            for contract in contracts
            if _is_month_contract(symbol, contract)
        }
        if any(not _is_month_contract(symbol, contract) for contract in contracts):
            label = f"{symbol}9999"
        elif len(months) > 1:
            raise ValidationError(
                f"品种 {symbol} 回测出现多个月份合约 {sorted(months)}："
                "同品种同刻只允许一个合约标签"
            )
        else:
            label = next(iter(months))
        normalized[symbol] = [
            bar if str(bar.contract or "") == label else replace(bar, contract=label)
            for bar in bars
        ]
    return normalized


class RollBook:
    """symbol → 按时间升序的换月事件。"""

    def __init__(
        self, events: dict[str, list[RollEvent]], *, source_present: bool = True
    ) -> None:
        # 保留“有 key 但区间内 0 条”的品种，报告才能区分 NO_EVENT_DATA /
        # NO_EVENT_IN_RANGE（设计 §4 两种文案）。
        # source_present：事件文件是否存在。缺文件时报告须显式标记
        # NO_ROLL_DATA，不能伪装成“该品种无事件/不适用”（P1-3）。
        self.source_present = source_present
        self._known = set(events)
        self._events = {
            symbol: sorted(rows, key=lambda item: item.ts)
            for symbol, rows in events.items()
            if rows
        }
        # 精确匹配置信度高于大小写兜底：先建全量索引，冲突时保留首个。
        self._by_lower: dict[str, str] = {}
        for symbol in sorted(self._known):
            self._by_lower.setdefault(symbol.lower(), symbol)

    def _key_for(self, symbol: str) -> str | None:
        """先精确匹配，未命中再大小写不敏感兜底（81 品种中 29 个是大写 key）。"""
        if symbol in self._known:
            return symbol
        return self._by_lower.get(symbol.strip().lower())

    def has_symbol(self, symbol: str) -> bool:
        """事件文件是否包含该品种 key（含区间裁剪后 0 条的情况）。"""
        return self._key_for(symbol) is not None

    @classmethod
    def load(cls, path: str | Path) -> RollBook:
        file = Path(path)
        if not file.exists():
            return cls({}, source_present=False)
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
        key = self._key_for(symbol)
        return list(self._events.get(key, [])) if key is not None else []

    def within(self, start: date | None, end: date | None) -> RollBook:
        """只保留 ``ts`` 自然日落在 [start, end] 的事件（含起止；None 不限）。

        回测限定日期区间时必须先裁剪：区间前的历史换月不应在区间首根 bar 被
        批量执行并触发 pause，也不应计入 roll_count 等报告统计。
        ``adjust_bars`` 只使用 ``event.ts > bar.ts`` 的事件，区间前事件本就不会
        参与区间内 bar 的后复权，因此无需为复权保留区间前基准事件。
        """
        if start is None and end is None:
            return self
        filtered = {
            symbol: [
                event
                for event in rows
                if (start is None or event.ts.date() >= start)
                and (end is None or event.ts.date() <= end)
            ]
            for symbol, rows in self._events.items()
        }
        kept = RollBook(filtered, source_present=self.source_present)
        # 区间裁剪不能丢“品种有没有事件数据”这一信息（F6 文案分流）。
        kept._known = set(self._known)
        kept._by_lower = dict(self._by_lower)
        return kept

    def symbols(self) -> list[str]:
        return sorted(self._events)

    def at(self, ts: datetime) -> list[RollEvent]:
        return [event for rows in self._events.values() for event in rows if event.ts == ts]

    def stats(self, symbols: list[str] | None = None) -> dict[str, int]:
        rows = [
            event for symbol in (symbols or self.symbols()) for event in self.events(symbol)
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
        key = self._key_for(bars[0].symbol) if bars else None
        events = self._events.get(key, []) if key is not None else []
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


__all__ = ["RollBook", "RollEvent", "normalize_contracts"]
