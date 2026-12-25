"""tq_stream 批量行情 ``md.quotes.batch`` 契约测试。

覆盖：单条汇总 payload（last/change/pre_settlement/bid1/ask1/ts/source/quality）、
昨结算涨跌口径、收盘/盘中/过期/不可用质量、订阅失败品种占位、86 品种完整性，
以及发布器的 200–500ms 节流与「内容无变化不重发」（收盘/心跳不刷屏）。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

from futures_trading.common.instrument_registry import known_symbols
from futures_trading.processes.tq_quote import (
    QUOTE_BATCH_CHANNEL,
    QUOTE_BATCH_INTERVAL_SECONDS,
    QuoteBatchPublisher,
    _batch_payload,
)

# 2026-11-10（周二）09:30，rb 日盘交易时段内。
NOW = datetime(2026, 11, 10, 9, 30, 0)


def _quote(
    ts: str = "2026-11-10 09:30:00",
    last: object = "3510",
    pre_settlement: object = "3500",
) -> SimpleNamespace:
    """TQSDK Quote 替身（datetime 是北京时间字符串，区别于 kline 纳秒纪元）。"""
    return SimpleNamespace(
        datetime=ts,
        last_price=last,
        volume=1000,
        open_interest=500,
        bid_price1="3509",
        bid_volume1=10,
        ask_price1="3511",
        ask_volume1=12,
        pre_close="3505",
        pre_settlement=pre_settlement,
        open="3502",
        highest="3520",
        lowest="3490",
        average="3506",
        amount=1234567,
        underlying_symbol="SHFE.rb2701",
    )


class TestBatchPayload:
    def test_payload_carries_required_fields(self) -> None:
        batch = _batch_payload({"rb": _quote()}, now=NOW)
        assert batch["type"] == "quotes.batch"
        assert batch["source"] == "tq"
        assert batch["count"] == 1
        assert batch["ts"] == "2026-11-10 09:30:00"
        entry = batch["quotes"]["rb"]
        assert entry["symbol"] == "rb"
        assert entry["contract"] == "SHFE.rb2701"
        assert entry["last"] == "3510"
        assert entry["pre_settlement"] == "3500"
        assert entry["bid1"] == "3509"
        assert entry["ask1"] == "3511"
        assert entry["ts"] == "2026-11-10 09:30:00"
        assert entry["source"] == "tq"
        assert entry["quality"] == "display_only"
        assert entry["available"] is True
        # TQ 不是执行源：批量行情永不 executable（LIVE 只认本账号 CTP）
        assert entry["executable"] is False
        assert entry["live"] is True

    def test_change_uses_pre_settlement_not_pre_close(self) -> None:
        entry = _batch_payload({"rb": _quote()}, now=NOW)["quotes"]["rb"]
        assert entry["change"] == 10.0
        assert entry["change_pct"] == 0.29

    def test_contract_for_overrides_stale_quote_underlying(self) -> None:
        entry = _batch_payload({"ec": _quote()}, now=NOW, contract_for=lambda _s: "ec2703")["quotes"]["ec"]
        assert entry["contract"] == "ec2703"

    def test_missing_pre_settlement_has_no_change(self) -> None:
        entry = _batch_payload({"rb": _quote(pre_settlement=None)}, now=NOW)["quotes"]["rb"]
        assert entry["change"] is None
        assert entry["change_pct"] is None
        assert entry["last"] == "3510"

    def test_closed_quality_keeps_last_and_change(self) -> None:
        # 12:00 午休不在交易时段 → closed：可展示、不可执行，保留涨跌
        batch = _batch_payload({"rb": _quote()}, now=datetime(2026, 11, 10, 12, 0, 0))
        entry = batch["quotes"]["rb"]
        assert entry["quality"] == "closed"
        assert entry["available"] is True
        assert entry["executable"] is False
        assert entry["live"] is False
        assert entry["last"] == "3510"
        assert entry["change"] == 10.0

    def test_stale_quality_when_quote_older_than_display_window(self) -> None:
        entry = _batch_payload({"rb": _quote(ts="2026-11-10 09:25:00")}, now=NOW)["quotes"]["rb"]
        assert entry["quality"] == "stale"
        assert entry["available"] is True
        assert entry["live"] is False

    def test_missing_last_is_unavailable(self) -> None:
        entry = _batch_payload({"rb": _quote(last=None)}, now=NOW)["quotes"]["rb"]
        assert entry["last"] == ""
        assert entry["quality"] == "unavailable"
        assert entry["available"] is False
        assert entry["change"] is None

    def test_missing_quote_keeps_symbol_placeholder(self) -> None:
        """订阅失败/无 quote 的品种也输出 unavailable 占位，列表集合稳定。"""
        batch = _batch_payload({"rb": _quote()}, now=NOW, symbols=["rb", "hc"])
        assert batch["count"] == 2
        placeholder = batch["quotes"]["hc"]
        assert placeholder["quality"] == "unavailable"
        assert placeholder["available"] is False
        assert placeholder["contract"] == ""

    def test_86_symbols_in_single_batch(self) -> None:
        codes = sorted(known_symbols())
        assert len(codes) == 86  # 当前注册品种数量（变更时同步本断言）
        quotes = {code: _quote() for code in codes}
        batch = _batch_payload(quotes, now=NOW, symbols=codes)
        assert batch["count"] == 86
        assert set(batch["quotes"]) == set(codes)
        assert all(entry["source"] == "tq" for entry in batch["quotes"].values())


class _Clock:
    """可控单调时钟（发布器节流用）。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class TestPublisherThrottleAndDedup:
    def test_publishes_on_first_call(self) -> None:
        published: list[tuple[str, dict[str, Any]]] = []
        clock = _Clock()
        publisher = QuoteBatchPublisher(
            lambda name, payload: published.append((name, payload)),
            interval_seconds=QUOTE_BATCH_INTERVAL_SECONDS,
            clock=clock,
        )
        assert publisher.maybe_publish({"rb": _quote()}, now=NOW) is True
        assert len(published) == 1
        assert published[0][0] == QUOTE_BATCH_CHANNEL

    def test_throttles_changes_within_interval(self) -> None:
        published: list[tuple[str, dict[str, Any]]] = []
        clock = _Clock()
        publisher = QuoteBatchPublisher(
            lambda name, payload: published.append((name, payload)),
            interval_seconds=0.4,
            clock=clock,
        )
        quote = _quote()
        assert publisher.maybe_publish({"rb": quote}, now=NOW) is True
        # 节拍内即使内容变化也不发（等下一个汇总窗口）
        quote.last_price = "3512"
        clock.now = 0.1
        assert publisher.maybe_publish({"rb": quote}, now=NOW) is False
        clock.now = 0.4
        assert publisher.maybe_publish({"rb": quote}, now=NOW) is True
        assert len(published) == 2
        assert published[-1][1]["quotes"]["rb"]["last"] == "3512"

    def test_unchanged_content_is_not_republished(self) -> None:
        """收盘/休市/30s 心跳：内容相同即使节拍到点也不重发。"""
        published: list[tuple[str, dict[str, Any]]] = []
        clock = _Clock()
        publisher = QuoteBatchPublisher(
            lambda name, payload: published.append((name, payload)),
            interval_seconds=0.4,
            clock=clock,
        )
        quotes = {"rb": _quote()}
        assert publisher.maybe_publish(quotes, now=NOW) is True
        for step in range(1, 11):
            clock.now = step * 5.0  # 模拟 5s 心跳唤醒
            assert publisher.maybe_publish(quotes, now=NOW) is False
        assert len(published) == 1

    def test_force_initial_batch_still_deduplicated(self) -> None:
        published: list[tuple[str, dict[str, Any]]] = []
        clock = _Clock()
        publisher = QuoteBatchPublisher(
            lambda name, payload: published.append((name, payload)),
            interval_seconds=0.4,
            clock=clock,
        )
        quotes = {"rb": _quote()}
        assert publisher.maybe_publish(quotes, now=NOW, force=True) is True
        assert publisher.maybe_publish(quotes, now=NOW, force=True) is False
        assert len(published) == 1
