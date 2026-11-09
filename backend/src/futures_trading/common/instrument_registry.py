"""内置品种元数据注册表。

M1 回测即用：常见品种的乘数/最小变动价位/保证金比例（近似值，
实盘前应以期货公司实际标准校正——已列入 M4 校准清单）。
PG instruments 表有记录时优先用库里的。
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

from ..trading.domain.model.instrument import ContractStatus, Exchange, Instrument

# 无 ExHq/tqsdk 行情源的品种（稻谷麦类，市场几乎无成交、长期停更）：
# 取数与缺口/覆盖检查统一引用本常量，避免多处复制后口径漂移。
NO_SOURCE_SYMBOLS = frozenset({"JR", "LR", "PM", "RI", "WH"})

# symbol -> (name, exchange, multiplier, tick_size, margin_rate)
_SPECS: dict[str, tuple[str, Exchange, Decimal, Decimal, Decimal]] = {
    "rb": ("螺纹钢", Exchange.SHFE, Decimal("10"), Decimal("1"), Decimal("0.12")),
    "hc": ("热轧卷板", Exchange.SHFE, Decimal("10"), Decimal("1"), Decimal("0.12")),
    "i": ("铁矿石", Exchange.DCE, Decimal("100"), Decimal("0.5"), Decimal("0.13")),
    "j": ("焦炭", Exchange.DCE, Decimal("100"), Decimal("0.5"), Decimal("0.15")),
    "jm": ("焦煤", Exchange.DCE, Decimal("60"), Decimal("0.5"), Decimal("0.15")),
    "m": ("豆粕", Exchange.DCE, Decimal("10"), Decimal("1"), Decimal("0.10")),
    "y": ("豆油", Exchange.DCE, Decimal("10"), Decimal("2"), Decimal("0.10")),
    "TA": ("精对苯二甲酸", Exchange.CZCE, Decimal("5"), Decimal("2"), Decimal("0.10")),
    "MA": ("甲醇", Exchange.CZCE, Decimal("10"), Decimal("1"), Decimal("0.10")),
    "CF": ("棉花", Exchange.CZCE, Decimal("5"), Decimal("5"), Decimal("0.10")),
    "IF": ("沪深300股指", Exchange.CFFEX, Decimal("300"), Decimal("0.2"), Decimal("0.12")),
    "IC": ("中证500股指", Exchange.CFFEX, Decimal("200"), Decimal("0.2"), Decimal("0.12")),
    "au": ("黄金", Exchange.SHFE, Decimal("1000"), Decimal("0.02"), Decimal("0.09")),
    "ag": ("白银", Exchange.SHFE, Decimal("15"), Decimal("1"), Decimal("0.12")),
    "cu": ("铜", Exchange.SHFE, Decimal("5"), Decimal("10"), Decimal("0.12")),
}


def _load_catalog() -> dict[str, dict[str, str]]:
    """加载全市场品种目录（scripts/data/fetch_instruments.py 生成，覆盖 80+ 品种）。

    目录缺失/损坏不影响内置品种——返回空表即可（内置 _SPECS 仍是真相源的兜底）。
    """
    path = Path(__file__).with_name("instrument_catalog.json")
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # 损坏时降级到内置表
        print(f"[registry] 品种目录加载失败，仅用内置元数据: {exc}", file=sys.stderr)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


_CATALOG: dict[str, dict[str, str]] = _load_catalog()


def _spec_of(symbol: str) -> tuple[str, Exchange, Decimal, Decimal, Decimal] | None:
    """内置表优先（精确），其次外部目录（含估算项）。"""
    spec = _SPECS.get(symbol)
    if spec is not None:
        return spec
    item = _CATALOG.get(symbol)
    if item is None:
        return None
    try:
        exchange = Exchange[str(item.get("exchange", "")).upper()]
    except KeyError:
        return None
    return (
        str(item.get("name", symbol)),
        exchange,
        Decimal(str(item.get("multiplier", "10"))),
        Decimal(str(item.get("tick_size", "1"))),
        Decimal(str(item.get("margin_rate", "0.15"))),
    )


def get_instrument(symbol: str, contract: str | None = None) -> Instrument:
    """取品种元数据；contract 缺省用 {symbol}9999（回测视角的虚拟主力）。

    来源：内置 _SPECS（精确）→ instrument_catalog.json（全市场，可能估算）。
    """
    spec = _spec_of(symbol)
    if spec is None:
        raise KeyError(
            f"品种 {symbol} 无元数据（已支持 {len(_SPECS) + len(_CATALOG)} 个）；"
            "请先运行 scripts/data/fetch_instruments.py 生成品种目录"
        )
    name, exchange, multiplier, tick_size, margin_rate = spec
    return Instrument(
        symbol=symbol,
        contract=contract or f"{symbol}9999",
        name=name,
        exchange=exchange,
        multiplier=multiplier,
        tick_size=tick_size,
        margin_rate=margin_rate,
        status=ContractStatus.MAIN,
    )


def known_symbols() -> list[str]:
    """内置 + 目录并集（去重、排序）——行情中心据此列出全市场品种。"""
    return sorted(set(_SPECS) | set(_CATALOG))
