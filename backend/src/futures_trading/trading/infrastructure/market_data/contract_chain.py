"""主力合约历史映射（M4-D 数据层基础）。

当前主连行情是拼接序列，换月会跳空。要做“主连链回测”，先需要
`交易日 × 品种 → 真实合约` 映射；本模块只负责映射的读取/查询/应用，
不负责拉取（拉取见 scripts/data/fetch_contract_map.py）。

JSON 格式：
{
  "rb": {"2026-01-05": "rb2605", "2026-02-02": "rb2610"},
  ...
}
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from futures_trading.common.instrument import is_contract_of

from ....common.errors import ValidationError
from ....common.market_data_dto import Bar
from ....common.trading_calendar import trading_day_of

_CONTRACT_RE = re.compile(r"^[A-Za-z]+\d+$")


def _target_day(day: date | datetime) -> date:
    """datetime 按全项目唯一口径转交易日；date 原样保留。

    夜盘 21:00 起的自然日属于下一交易日，直接用 ``day.date()`` 会映射到
    旧合约（换月日夜盘尤其明显）。date 调用方已明确是交易日，不做转换。
    """
    return trading_day_of(day) if isinstance(day, datetime) else day


class MainContractMap:
    """symbol → 日期 → 具体合约。"""

    def __init__(self, mapping: dict[str, dict[str, str]]) -> None:
        self._mapping: dict[str, dict[date, str]] = {}
        for symbol, rows in mapping.items():
            parsed: dict[date, str] = {}
            for day_text, contract in rows.items():
                if not _CONTRACT_RE.match(str(contract)) or not is_contract_of(str(symbol), str(contract)):
                    continue
                try:
                    day = date.fromisoformat(str(day_text)[:10])
                except ValueError:
                    continue
                parsed[day] = str(contract)
            if parsed:
                self._mapping[str(symbol)] = dict(sorted(parsed.items()))

    @classmethod
    def load(cls, path: str | Path) -> MainContractMap:
        file = Path(path)
        if not file.exists():
            raise ValidationError(f"主力合约映射不存在：{file}")
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValidationError(f"主力合约映射读取失败：{exc}") from exc
        if not isinstance(raw, dict):
            raise ValidationError("主力合约映射必须是 {symbol: {date: contract}}")
        return cls({str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)})

    def has_symbol(self, symbol: str) -> bool:
        return bool(self._mapping.get(symbol))

    def contract_for(self, symbol: str, day: date | datetime) -> str | None:
        """返回该交易日或之前最近一次主力合约。

        datetime 输入先转交易日（夜盘归下一交易日）；无更早映射返回 None。
        """
        rows = self._mapping.get(symbol)
        if not rows:
            return None
        target = _target_day(day)
        latest: str | None = None
        for roll_day, contract in rows.items():
            if roll_day > target:
                break
            latest = contract
        return latest

    def has_mapping(self, symbol: str, day: date | datetime) -> bool:
        """该交易日是否有显式映射（严格覆盖，不向前后延伸）。

        数据修复/启动 seed 需要在映射未覆盖的日期跳过而不是猜一个旧合约：
        ``contract_for`` 的“最近一次”语义适合回测，但不适合区分“映射缺失”。
        """
        target = _target_day(day)
        return target in self._mapping.get(symbol, {})

    def roll_days(self, symbol: str) -> list[date]:
        rows = self._mapping.get(symbol, {})
        days = list(rows)
        return [day for index, day in enumerate(days) if index == 0 or rows[day] != rows[days[index - 1]]]

    def apply_to_bars(self, bars: list[Bar], symbol: str | None = None) -> list[Bar]:
        """给 bars 打上映射后的真实合约（价格不动，仅合约标签）。

        已有同品种具体合约标签的 bar 保留原标签，不再用 TQ 主力映射覆盖。
        历史段（2026-12-10 之前）canonical 换月按 TDX L8/L9 的实际切换，
        TQ mainmap 可能与它差一个交易日；若强行覆盖，会把旧合约的 bar
        标成新合约（如 eb 2026-01-21 日盘/夜盘）。main map 只用于补齐
        连续码/空标签等无法落到具体合约的 bar。
        """
        result: list[Bar] = []
        for bar in bars:
            target_symbol = symbol or bar.symbol
            current = str(getattr(bar, "contract", "") or "").strip()
            if current and _CONTRACT_RE.match(current) and is_contract_of(target_symbol, current):
                result.append(bar)
                continue
            contract = self.contract_for(target_symbol, bar.ts)
            result.append(replace(bar, contract=contract) if contract else bar)
        return result


def load_contract_map(path: str | Path | None = None) -> MainContractMap:
    from .parquet_store import DATA_ROOT

    file = Path(path) if path is not None else DATA_ROOT / "main_contract_history.json"
    return MainContractMap.load(file)


__all__ = ["MainContractMap", "load_contract_map"]
