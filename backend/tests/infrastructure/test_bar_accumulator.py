"""BarAccumulator 落盘纪律：md.bar.* 只写 TQ 定稿 final，forming/provisional 不落盘。

tq_stream 开启秒级 forming 后，同一分钟会先发多条 final=false 再发 final=true；
TQ final 缺失时还会发 final=true、provisional=true 的 tick 兜底末根。
这里锁定“落盘只认非 provisional 的 final”，防止未定稿 OHLCV 污染 min1 历史，
也避免重启后的策略恢复/回测读到暂定末根。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from futures_trading.trading.infrastructure.market_data import bar_accumulator
from futures_trading.trading.infrastructure.market_data.bar_accumulator import BarAccumulator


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


def _bar_payload(
    *, final: object, interval: int = 1, close: str = "3500", provisional: bool = False
) -> dict[str, Any]:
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
        "provisional": provisional,
    }


@pytest.mark.asyncio
async def test_only_final_payload_is_persisted(monkeypatch: pytest.MonkeyPatch) -> None:
    appended: list[tuple[str, str, float]] = []

    def fake_append(bars: list[Any], symbol: str, interval: str, **_kwargs: Any) -> int:
        appended.append((symbol, interval, float(bars[0].close)))
        return len(bars)

    monkeypatch.delenv("ATS_PERSIST_MIN1", raising=False)
    monkeypatch.setenv("ATS_PERSIST_BARS", "1")
    monkeypatch.setattr(bar_accumulator, "append_bars", fake_append)

    bus = FakeBus(
        [
            ("md.bar.rb", _bar_payload(final=False, close="3500")),
            ("md.bar.rb", _bar_payload(final=False, close="3501")),
            ("md.bar.rb", _bar_payload(final=True, close="3505")),
            # tick 兜底的 provisional final=true 只服务页面展示，不得落盘
            ("md.bar.rb", _bar_payload(final=True, close="7777", provisional=True)),
            ("md.bar.rb", _bar_payload(final=None, close="9999")),
            ("md.bar.rb", _bar_payload(final=True, interval=5, close="8888")),
        ]
    )
    await BarAccumulator(bus=bus, symbols=["rb"]).run()

    assert appended == [("rb", "min1", 3505.0)]
    assert bus.closed is True


def _one_final_message() -> FakeBus:
    return FakeBus([("md.bar.rb", _bar_payload(final=True, close="3505"))])


@pytest.mark.asyncio
async def test_legacy_persist_min1_env_still_enables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧变量 ATS_PERSIST_MIN1 仍作兼容回退（部署窗口内不能断落盘）。"""
    appended: list[str] = []

    def fake_append(bars: list[Any], _symbol: str, interval: str, **_kwargs: Any) -> int:
        appended.append(interval)
        return len(bars)

    monkeypatch.delenv("ATS_PERSIST_BARS", raising=False)
    monkeypatch.setenv("ATS_PERSIST_MIN1", "1")
    monkeypatch.setattr(bar_accumulator, "append_bars", fake_append)

    await BarAccumulator(bus=_one_final_message(), symbols=["rb"]).run()
    assert appended == ["min1"]


@pytest.mark.asyncio
async def test_new_persist_bars_env_wins_over_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ATS_PERSIST_BARS 优先：显式关闭时即使旧变量=1 也不落盘。"""
    appended: list[str] = []

    def fake_append(bars: list[Any], _symbol: str, interval: str, **_kwargs: Any) -> int:
        appended.append(interval)
        return len(bars)

    monkeypatch.setenv("ATS_PERSIST_BARS", "0")
    monkeypatch.setenv("ATS_PERSIST_MIN1", "1")
    monkeypatch.setattr(bar_accumulator, "append_bars", fake_append)

    await BarAccumulator(bus=_one_final_message(), symbols=["rb"]).run()
    assert appended == []


@pytest.mark.asyncio
async def test_unset_switches_default_to_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """min1 聚合层默认不落盘（SimNow 仿真价不能污染真实历史）。"""
    appended: list[str] = []

    def fake_append(bars: list[Any], _symbol: str, interval: str, **_kwargs: Any) -> int:
        appended.append(interval)
        return len(bars)

    monkeypatch.delenv("ATS_PERSIST_BARS", raising=False)
    monkeypatch.delenv("ATS_PERSIST_MIN1", raising=False)
    monkeypatch.setattr(bar_accumulator, "append_bars", fake_append)

    await BarAccumulator(bus=_one_final_message(), symbols=["rb"]).run()
    assert appended == []


class _PublishBus(FakeBus):
    def __init__(self, messages: list[tuple[str, dict[str, Any]]]) -> None:
        super().__init__(messages)
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


@pytest.mark.asyncio
async def test_canonical_source_is_persisted_and_skip_existing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CTP-B：min1 落盘带 source，且 skip_existing 不覆盖已有 ts。"""
    received: list[dict[str, Any]] = []

    def fake_append(_bars: list[Any], _symbol: str, interval: str, **kwargs: Any) -> int:
        received.append({"interval": interval, **kwargs})
        kwargs["on_skipped"]([datetime(2026, 11, 10, 9, 1)])
        return 0

    monkeypatch.setenv("ATS_PERSIST_BARS", "1")
    monkeypatch.setattr(bar_accumulator, "append_bars", fake_append)
    bus = _PublishBus(
        [("md.bar.rb", {**_bar_payload(final=True), "source": "ctp"})]
    )

    await BarAccumulator(bus=bus, symbols=["rb"]).run()

    assert received[0]["interval"] == "min1"
    assert received[0]["source"] == "ctp"
    assert received[0]["skip_existing"] is True
    assert bus.published[0][0] == "md.bar.persist_skipped_existing"
    assert bus.published[0][1]["event"] == "BAR_PERSIST_SKIPPED_EXISTING"


@pytest.mark.asyncio
async def test_missing_source_does_not_write_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧发布端无 source：不把 legacy 写进新行（保持缺失由读端解释）。"""
    received: list[dict[str, Any]] = []

    def fake_append(_bars: list[Any], _symbol: str, _interval: str, **kwargs: Any) -> int:
        received.append(kwargs)
        return len(_bars)

    monkeypatch.setenv("ATS_PERSIST_BARS", "1")
    monkeypatch.setattr(bar_accumulator, "append_bars", fake_append)

    await BarAccumulator(
        bus=FakeBus([("md.bar.rb", _bar_payload(final=True))]), symbols=["rb"]
    ).run()
    assert received[0]["source"] is None
