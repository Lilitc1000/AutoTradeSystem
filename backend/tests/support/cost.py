"""测试用 CostModel 构造器（tests/support，非 pytest 收集文件）。

A2 起回测引擎不再有 1 tick / 10 元/手的默认成本路径，测试必须显式注入
``CostModel``。这里提供**测试口径**的等价构造：

- ``legacy_cost_model``：1 tick 滑点 + 10 元/手、保证金 12%，用于保持既有
  回测/IR 断言（旧测试的数值口径），**不是生产默认**；
- ``default_cost_model``：滑点 0 + 交易所标准 + 0.01 元/手（与 seed 默认一致），
  用于 A2 新测试；
- ``bucket_cost_model``：平今≠平昨（20/10）+ 0.01 元/手、滑点 0，用于暴露
  今昨桶选择错误（等费率 profile 会掩盖桶 bug）。

只提供构造，不含断言逻辑。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from futures_trading.common.cost_contract import CommissionMode, CostProfile, SlippageConfig, SlippageMode
from futures_trading.trading.domain.service.cost_model import CostModel

TEST_EFFECTIVE_FROM = date(2020, 1, 1)


def legacy_cost_model(
    *,
    symbol: str = "rb",
    symbols: Sequence[str] | None = None,
    exchange: str = "SHFE",
    commission_per_lot: Decimal = Decimal("10"),
    ticks: Decimal = Decimal("1"),
    margin_rate: Decimal = Decimal("0.12"),
) -> CostModel:
    """旧测试口径：1 tick 滑点 + 每手固定手续费（仅测试夹具）。"""
    names = tuple(symbols) if symbols is not None else (symbol,)
    profiles = [
        CostProfile(
            symbol=name,
            effective_from=TEST_EFFECTIVE_FROM,
            exchange=exchange,
            commission_mode=CommissionMode.PER_LOT,
            open_per_lot=commission_per_lot,
            close_per_lot=commission_per_lot,
            close_today_per_lot=commission_per_lot,
            close_yesterday_per_lot=commission_per_lot,
            broker_per_lot_fee=Decimal("0"),
            margin_exchange_rate=margin_rate,
        )
        for name in names
    ]
    return CostModel(
        profiles,
        slippage=SlippageConfig(mode=SlippageMode.TICKS, value=ticks),
    )


def default_cost_model(
    *,
    symbol: str = "rb",
    exchange: str = "SHFE",
    commission_mode: CommissionMode = CommissionMode.PER_LOT,
    open_per_lot: Decimal = Decimal("10"),
    open_rate: Decimal = Decimal("0"),
    close_today_per_lot: Decimal = Decimal("10"),
    close_yesterday_per_lot: Decimal = Decimal("10"),
    broker_per_lot_fee: Decimal = Decimal("0.01"),
    margin_rate: Decimal = Decimal("0.12"),
) -> CostModel:
    """A2 默认口径：滑点 0、交易所标准 + 0.01 元/手、保证金不加收。"""
    profile = CostProfile(
        symbol=symbol,
        effective_from=TEST_EFFECTIVE_FROM,
        exchange=exchange,
        commission_mode=commission_mode,
        open_per_lot=open_per_lot,
        open_rate=open_rate,
        close_today_per_lot=close_today_per_lot,
        close_today_rate=open_rate,
        close_yesterday_per_lot=close_yesterday_per_lot,
        close_yesterday_rate=open_rate,
        broker_per_lot_fee=broker_per_lot_fee,
        margin_exchange_rate=margin_rate,
    )
    return CostModel([profile])


def bucket_cost_model(
    *,
    symbol: str = "rb",
    exchange: str = "SHFE",
    open_per_lot: Decimal = Decimal("10"),
    close_today_per_lot: Decimal = Decimal("20"),
    close_yesterday_per_lot: Decimal = Decimal("10"),
    broker_per_lot_fee: Decimal = Decimal("0.01"),
    margin_rate: Decimal = Decimal("0.12"),
) -> CostModel:
    """平今≠平昨的测试口径（默认平今 20/平昨 10 + 0.01 元/手，滑点 NONE）。

    任何“今昨桶选错”都会体现在手续费上，不能用等费率 profile 掩盖。
    """
    profile = CostProfile(
        symbol=symbol,
        effective_from=TEST_EFFECTIVE_FROM,
        exchange=exchange,
        commission_mode=CommissionMode.PER_LOT,
        open_per_lot=open_per_lot,
        close_today_per_lot=close_today_per_lot,
        close_yesterday_per_lot=close_yesterday_per_lot,
        broker_per_lot_fee=broker_per_lot_fee,
        margin_exchange_rate=margin_rate,
    )
    return CostModel([profile])


__all__ = [
    "TEST_EFFECTIVE_FROM",
    "bucket_cost_model",
    "default_cost_model",
    "legacy_cost_model",
]
