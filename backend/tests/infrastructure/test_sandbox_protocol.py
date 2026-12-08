"""沙箱协议：Bar 的 final 三态必须原样透传（F-82 A1-3）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.platform.sandbox_protocol import bar_from_payload, bar_to_payload


def _bar(final: bool | None) -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=1,
        ts=datetime(2026, 10, 22, 9, 0),
        open=Price(Decimal("3500")),
        high=Price(Decimal("3510")),
        low=Price(Decimal("3490")),
        close=Price(Decimal("3505")),
        volume=Quantity(Decimal("100")),
        open_interest=Quantity(Decimal("12345")),
        contract="rb2701",
        final=final,
    )


def test_bar_payload_roundtrip_preserves_final() -> None:
    assert bar_from_payload(bar_to_payload(_bar(True))).final is True
    assert bar_from_payload(bar_to_payload(_bar(False))).final is False


def test_missing_final_is_non_terminal() -> None:
    payload = bar_to_payload(_bar(True))
    payload.pop("final")
    assert bar_from_payload(payload).final is None


def test_historical_bar_defaults_to_final() -> None:
    bar = Bar(
        symbol="rb",
        interval_minutes=1,
        ts=datetime(2026, 10, 22, 9, 0),
        open=Price(Decimal("3500")),
        high=Price(Decimal("3510")),
        low=Price(Decimal("3490")),
        close=Price(Decimal("3505")),
        volume=Quantity(Decimal("100")),
    )
    assert bar.final is True
