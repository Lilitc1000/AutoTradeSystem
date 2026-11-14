"""BarAccumulator 落盘纪律：md.bar.* 只写 final，forming/缺 final 不落盘。

tq_stream 开启秒级 forming 后，同一分钟会先发多条 final=false 再发 final=true；
这里锁定“落盘只认 final”，防止未定稿 OHLCV 污染 min1 历史。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from futures_trading.trading.infrastructure import bar_accumulator
from futures_trading.trading.infrastructure.bar_accumulator import BarAccumulator


class FakeBus:
    def __init__(self, messages: list[tuple[str, dict[str, Any]]]) -> None:
        self.messages = messages
        self.closed = False

    async def subscribe(self, *channels: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        del channels  # 测试只回放预置消息
        for channel, payload in self.messages:
            yield channel, payload

    async def close(self) -> None:
        self.closed = True


def _bar_payload(*, final: object, interval: int = 1, close: str = "3500") -> dict[str, Any]:
    return {
        "symbol": "rb",
        "contract": "rb2701",
        "interval_minutes": interval,
        "ts": "2026-11-10T09:01:00",
        "open": "3498",
        "high": "3502",
        "low": "3495",
        "close": close,
        "volume": "10",
        "open_interest": "500",
        "final": final,
    }


@pytest.mark.asyncio
async def test_only_final_payload_is_persisted(monkeypatch: pytest.MonkeyPatch) -> None:
    appended: list[tuple[str, str, float]] = []

    def fake_append(bars: list[Any], symbol: str, interval: str) -> int:
        appended.append((symbol, interval, float(bars[0].close)))
        return len(bars)

    monkeypatch.setenv("ATS_PERSIST_MIN1", "1")
    monkeypatch.setattr(bar_accumulator, "append_bars", fake_append)

    bus = FakeBus(
        [
            ("md.bar.rb", _bar_payload(final=False, close="3500")),
            ("md.bar.rb", _bar_payload(final=False, close="3501")),
            ("md.bar.rb", _bar_payload(final=True, close="3505")),
            ("md.bar.rb", _bar_payload(final=None, close="9999")),
            ("md.bar.rb", _bar_payload(final=True, interval=5, close="8888")),
        ]
    )
    await BarAccumulator(bus=bus, symbols=["rb"]).run()

    assert appended == [("rb", "min1", 3505.0)]
    assert bus.closed is True
