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

from .instrument import ContractStatus, Exchange, Instrument

# 无 ExHq/tqsdk 行情源的品种（稻谷麦类，市场几乎无成交、长期停更）：
# 取数与缺口/覆盖检查统一引用本常量，避免多处复制后口径漂移。
NO_SOURCE_SYMBOLS = frozenset({"JR", "LR", "PM", "RI", "WH"})


class InstrumentCatalogUnavailable(RuntimeError):
    """严格目录不可用：文件缺失/不可读/解析失败/条目无法完整构建。

    市场页旧行为（``_load_catalog`` 空表/内置兜底）保持不变；滚动名单自动跟踪
    必须 fail-closed，禁止把空目录或仅内置表当完整目录评估。
    """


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


def load_strict_catalog() -> dict[str, dict[str, str]]:
    """严格读取并校验 ``instrument_catalog.json``（滚动名单专用入口）。

    与 ``_load_catalog`` 不同：缺失/不可读/JSON 解析失败/空对象/条目结构或
    数值非法均抛 ``InstrumentCatalogUnavailable``，绝不回退内置表或空目录。
    只读校验，不改变市场页使用的进程级 ``_CATALOG`` 缓存。
    """
    path = Path(__file__).with_name("instrument_catalog.json")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise InstrumentCatalogUnavailable(f"品种目录不可读：{path.name}（{type(exc).__name__}）") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise InstrumentCatalogUnavailable(f"品种目录解析失败：{path.name}（{exc}）") from exc
    if not isinstance(raw, dict) or not raw:
        raise InstrumentCatalogUnavailable("品种目录为空或不是 JSON 对象")
    validated: dict[str, dict[str, str]] = {}
    for symbol, item in raw.items():
        if not isinstance(symbol, str) or not symbol.strip():
            raise InstrumentCatalogUnavailable("品种目录包含空/非法 symbol")
        if not isinstance(item, dict):
            raise InstrumentCatalogUnavailable(f"品种目录条目 {symbol} 不是对象")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise InstrumentCatalogUnavailable(f"品种目录条目 {symbol} 缺少 name")
        exchange = str(item.get("exchange", "")).upper()
        if exchange not in Exchange.__members__:
            raise InstrumentCatalogUnavailable(f"品种目录条目 {symbol} 的 exchange 非法：{item.get('exchange')!r}")
        for field_name in ("multiplier", "tick_size", "margin_rate"):
            try:
                number = Decimal(str(item.get(field_name)))
            except (ArithmeticError, ValueError) as exc:
                raise InstrumentCatalogUnavailable(
                    f"品种目录条目 {symbol} 的 {field_name} 非法：{item.get(field_name)!r}"
                ) from exc
            if not number.is_finite() or number <= 0:
                raise InstrumentCatalogUnavailable(
                    f"品种目录条目 {symbol} 的 {field_name} 必须为正数：{item.get(field_name)!r}"
                )
        validated[symbol] = {str(key): value for key, value in item.items()}
    # 内置表也必须可完整构建（乘数/最小变动/保证金率为正）。
    for symbol, spec in _SPECS.items():
        if not symbol or spec[2] <= 0 or spec[3] <= 0 or spec[4] <= 0:
            raise InstrumentCatalogUnavailable(f"内置品种元数据非法：{symbol}")
    return validated


def strict_known_symbols(catalog: dict[str, dict[str, str]] | None = None) -> list[str]:
    """严格目录快照对应的品种并集（内置 + 已校验 catalog，排序去重）。"""
    raw = load_strict_catalog() if catalog is None else catalog
    return sorted(set(_SPECS) | set(raw))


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
