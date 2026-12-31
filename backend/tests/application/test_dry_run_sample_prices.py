"""dry-run 样例价格口径：按乘数与最小变动价位推导，避免高乘数品种保证金误拒。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.trading.application.strategy.dry_run.dry_run_samples import (
    SAMPLE_TARGET_NOTIONAL,
    build_dry_run_sample,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import load_live_spec

CODE_OPEN = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    '        ctx.open(bar.symbol, "LONG", lots=1)\n'
)


def _plan(symbols: list[str]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "custom_code",
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "s1",
                "summary": "规则",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _spec(symbols: list[str]) -> Any:
    return load_live_spec(
        instance_id="dry-run-sample-price",
        kind="CODE",
        plan=_plan(symbols),
        source_code=CODE_OPEN,
        code_entrypoints={"s1": "S"},
        params_schema={},
        params={},
    )


@pytest.mark.parametrize("symbol", ["T", "TF", "TS", "IF", "rb", "i", "TA", "au", "cu"])
def test_sample_price_matches_target_notional_and_tick(symbol: str) -> None:
    """各品种样例名义约 100 万、价格对齐最小变动价位，默认 30% 保证金上限内。"""
    sample = build_dry_run_sample(_spec([symbol]), profile="minimal")
    bar = sample.bars[(symbol, "1m")][0]
    instrument = get_instrument(symbol)
    tick = Decimal(str(instrument.tick_size))
    multiplier = Decimal(str(instrument.multiplier))
    margin_rate = Decimal(str(instrument.margin_rate))

    notional = Decimal(bar.close) * multiplier
    assert SAMPLE_TARGET_NOTIONAL < notional <= SAMPLE_TARGET_NOTIONAL + Decimal("3") * tick * multiplier
    for value in (bar.open, bar.high, bar.low, bar.close):
        assert Decimal(value) % tick == 0
    assert Decimal(bar.low) > 0
    # 默认单品种保证金上限为初始资金 100 万的 30%。
    assert notional * margin_rate <= Decimal("300000")


def test_treasury_sample_price_is_near_par_not_hash_range() -> None:
    """T 样例价应在 100 附近，而非旧 symbol-hash 的 2000~4999。"""
    sample = build_dry_run_sample(_spec(["T"]), profile="minimal")
    bar = sample.bars[("T", "1m")][0]
    instrument = get_instrument("T")
    tick = Decimal(str(instrument.tick_size))

    assert Decimal("95") <= Decimal(bar.close) <= Decimal("105")
    assert Decimal(bar.high) - Decimal(bar.low) == tick * Decimal("20")
    assert Decimal(bar.close) - Decimal(bar.open) == tick * Decimal("3")
