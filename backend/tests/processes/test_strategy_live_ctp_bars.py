"""CTP-C：LIVE 策略 bar 选源与账号隔离（进程层）。

覆盖：LIVE 订阅/消费两个源频道、本账号 CTP 优先、宽限 TQ 回退标记、
迟到 CTP 只观测不重评、SIM 只消费 TQ、无 final 暂停新 OPEN 并恢复。
不连真实 Redis/DB（总线与会话由替身注入）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.platform.sandbox_protocol import bar_to_payload
from futures_trading.processes import strategy_core
from futures_trading.trading.application.strategy.live import strategy_live_bar_source as strategy_live_bar_source
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live.strategy_ir_runtime import IrOwnership
from futures_trading.trading.application.strategy.live.strategy_live_bar_source import (
    BAR_SOURCE_CTP,
    BAR_SOURCE_TQ,
    BAR_SOURCE_TQ_FALLBACK,
    BarSelection,
    LiveBarSelector,
)
from futures_trading.trading.application.strategy.live.strategy_live_outbox_plan import (
    LiveOutboxPlan,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance

pytestmark = pytest.mark.asyncio

BASE = datetime(2026, 1, 5, 9, 0)


def _bar(
    *,
    minutes: int,
    ts: datetime,
    open_price: str = "3500",
    close: str | None = None,
) -> Bar:
    value = Decimal(open_price)
    close_value = Decimal(close or open_price)
    return Bar(
        symbol="rb",
        interval_minutes=minutes,
        ts=ts,
        open=Price(value),
        high=Price(max(value, close_value) + Decimal("5")),
        low=Price(min(value, close_value) - Decimal("5")),
        close=Price(close_value),
        volume=Quantity(Decimal("100")),
        contract="rb2510",
        final=True,
    )


def _payload(bar: Bar, *, account_id: int | None = None, source: str | None = None) -> dict[str, object]:
    payload: dict[str, object] = dict(bar_to_payload(bar))
    if account_id is not None:
        payload["account_id"] = account_id
    if source is not None:
        payload["source"] = source
    return payload


class _ChannelBus:
    """按 (channel, payload) 序列产出的总线；只记录订阅频道（无报单发布通道）。"""

    def __init__(self, messages: list[tuple[str, dict[str, object]]]) -> None:
        self._messages = messages
        self.subscribed: tuple[str, ...] = ()

    async def subscribe(self, *channels: str) -> AsyncIterator[tuple[str, dict[str, object]]]:
        self.subscribed = channels
        for message in self._messages:
            yield message


class _FakeSessionContext:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeDatabase:
    def session(self) -> _FakeSessionContext:
        return _FakeSessionContext()


def _live_plan() -> dict[str, object]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "s1",
                "summary": "规则 s1",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _live_ir() -> dict[str, object]:
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "enabled": True,
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {
                    "after_open_bars": 0,
                    "after_close_bars": 0,
                    "scope": "entry",
                },
                "params": {},
            }
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


def _live(*, environment: str = "LIVE", account_id: int = 7) -> LiveInstance:
    spec = load_live_spec(
        instance_id="si-ctp-bars",
        kind="IR",
        plan=_live_plan(),
        ir=_live_ir(),
        initial_capital=Decimal("1000000"),
    )
    return LiveInstance(
        instance_id="si-ctp-bars",
        owner_id=1,
        account_id=account_id,
        environment=environment,
        status="RUNNING",
        spec=spec,
        symbols=("rb",),
        evaluation_timeframes=("15m",),
        execution_timeframe="1m",
        capital_slice=Decimal("1000000"),
    )


def _prepare(
    monkeypatch: pytest.MonkeyPatch,
    *,
    runtime_events: list[tuple[str, dict[str, object]]] | None = None,
    quote_price: Decimal | None = Decimal("3998"),
) -> tuple[strategy_core.StrategySupervisor, list[str], list[dict[str, object]]]:
    """替身注入：不连 DB/Redis；记录 flush、审计与交给 outbox 的报单。"""
    supervisor = strategy_core.StrategySupervisor()
    flushes: list[str] = []
    orders: list[dict[str, object]] = []
    audits = runtime_events if runtime_events is not None else []

    async def fake_flush(
        _runtime: object,
        _live_instance: LiveInstance,
        *,
        outbox: LiveOutboxPlan | None = None,
    ) -> set[str]:
        flushes.append("flush")
        if outbox is not None:
            orders.extend(leg.payload for leg in outbox.legs)
        return set()

    async def fake_account(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_heartbeat(_instance_id: str) -> None:
        return None

    async def fake_gate(*_args: object, **_kwargs: object) -> bool:
        return False

    async def fake_roll(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audits.append((action, detail))

    async def fake_log(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_reserve(_session: object, _reservations: object) -> set[str]:
        return set()

    async def fake_price(**_kwargs: object) -> Decimal | None:
        return quote_price

    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    monkeypatch.setattr(supervisor, "_ensure_account_unchanged", fake_account)
    monkeypatch.setattr(supervisor, "_apply_live_execution_gate", fake_gate)
    monkeypatch.setattr(supervisor, "_refresh_roll_gate", fake_roll)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "log_message", fake_log)
    monkeypatch.setattr(strategy_core, "heartbeat", fake_heartbeat)
    monkeypatch.setattr(strategy_core, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_live_flush, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_live_flush, "reserve_open_ownership", fake_reserve)
    monkeypatch.setattr(strategy_core, "live_execution_price", fake_price)
    return supervisor, flushes, orders


def _open_intent(runtime: object) -> object:
    opens = [
        intent
        for intent in runtime.intents  # type: ignore[attr-defined]  # 测试 fake/stub 动态属性 runtime.intents，静态类型未声明
        if intent.action == "OPEN"
    ]
    assert len(opens) == 1
    return opens[0]


async def test_live_ctp_bar_wins_and_tq_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """本账号 CTP final 先到：信号与执行都用 CTP，TQ 同 ts 不二次决策。"""
    signal_tq = _bar(minutes=15, ts=BASE, close="3500")
    signal_ctp = _bar(minutes=15, ts=BASE, close="3501")
    exec_tq = _bar(minutes=1, ts=BASE + timedelta(minutes=16), open_price="3502")
    exec_ctp = _bar(minutes=1, ts=BASE + timedelta(minutes=16), open_price="3503")
    bus = _ChannelBus(
        [
            ("md.bar.ctp.rb", _payload(signal_ctp, account_id=7)),
            ("md.bar.tq.rb", _payload(signal_tq, source="tq")),
            ("md.bar.ctp.rb", _payload(exec_ctp, account_id=7)),
            ("md.bar.tq.rb", _payload(exec_tq, source="tq")),
        ]
    )
    supervisor, _flushes, orders = _prepare(monkeypatch)
    runtime = create_live_runtime(_live().spec, bars={})
    runtime.enable_live()

    await supervisor._consume_live_bars(runtime, _live(), bus)  # type: ignore[arg-type]  # 测试 fake runtime/live 与 supervisor._consume_live_bars 签名类型不符

    assert set(bus.subscribed) == {"md.bar.ctp.rb", "md.bar.tq.rb"}
    assert len(orders) == 1
    assert orders[0]["limit_price"] == "3503"
    assert _open_intent(runtime).bar_source == BAR_SOURCE_CTP
    # 同 ts 的 TQ final 只被忽略，不产生第二次评估/决策。
    true_events = [event for event in runtime.events if event.event_type == "CONDITION_TRUE"]
    assert len(true_events) == 1


async def test_live_falls_back_to_tq_and_drops_late_ctp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宽限内无本账号 CTP → TQ 回退；迟到 CTP 只写审计、不重评。"""
    monkeypatch.setattr(strategy_live_bar_source, "LIVE_CTP_BAR_GRACE_SECONDS", 0.0)
    signal_tq = _bar(minutes=15, ts=BASE, close="3500")
    signal_ctp = _bar(minutes=15, ts=BASE, close="3600")
    exec_tq = _bar(minutes=1, ts=BASE + timedelta(minutes=16), open_price="3502")
    bus = _ChannelBus(
        [
            # B 账号 CTP：不属于本实例，不得参与选源。
            ("md.bar.ctp.rb", _payload(signal_ctp, account_id=8)),
            ("md.bar.tq.rb", _payload(signal_tq, source="tq")),
            ("md.bar.tq.rb", _payload(exec_tq, source="tq")),
            # 本账号 CTP 迟到（该 15m bar 已用 TQ 回退决策）。
            ("md.bar.ctp.rb", _payload(signal_ctp, account_id=7)),
        ]
    )
    audits: list[tuple[str, dict[str, object]]] = []
    supervisor, _flushes, orders = _prepare(monkeypatch, runtime_events=audits)
    runtime = create_live_runtime(_live().spec, bars={})
    runtime.enable_live()

    await supervisor._consume_live_bars(runtime, _live(), bus)  # type: ignore[arg-type]  # 测试 fake runtime/live 与 supervisor._consume_live_bars 签名类型不符

    assert len(orders) == 1
    # TQ 回退只决定时点；报单价必须取本账号 CTP 报价（不是 TQ 执行 bar open）。
    assert orders[0]["limit_price"] == "3998"
    intent = _open_intent(runtime)
    assert intent.bar_source == BAR_SOURCE_TQ_FALLBACK
    late = [item for item in audits if item[0] == "strategy.bar_late_source_dropped"]
    assert len(late) == 1
    assert late[0][1]["late_source"] == "ctp"
    assert late[0][1]["selected_source"] == BAR_SOURCE_TQ_FALLBACK
    # 迟到 CTP 不产生第二次条件评估。
    true_events = [event for event in runtime.events if event.event_type == "CONDITION_TRUE"]
    assert len(true_events) == 1


async def test_sim_consumes_only_tq_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    """SIM 只订阅/消费 md.bar.tq；CTP 源消息即使投递也不得驱动策略。"""
    signal_tq = _bar(minutes=15, ts=BASE, close="3500")
    signal_ctp = _bar(minutes=15, ts=BASE, close="3600")
    exec_tq = _bar(minutes=1, ts=BASE + timedelta(minutes=16), open_price="3502")
    exec_ctp = _bar(minutes=1, ts=BASE + timedelta(minutes=16), open_price="3603")
    bus = _ChannelBus(
        [
            ("md.bar.ctp.rb", _payload(signal_ctp, account_id=7)),
            ("md.bar.ctp.rb", _payload(exec_ctp, account_id=7)),
            ("md.bar.tq.rb", _payload(signal_tq, source="tq")),
            ("md.bar.tq.rb", _payload(exec_tq, source="tq")),
        ]
    )
    supervisor, _flushes, orders = _prepare(monkeypatch)
    runtime = create_live_runtime(_live(environment="SIM").spec, bars={})
    runtime.enable_live()

    await supervisor._consume_live_bars(
        runtime,
        _live(environment="SIM"),
        bus,  # type: ignore[arg-type]  # 测试 fake runtime/live 与 supervisor._consume_live_bars 签名类型不符
    )

    assert set(bus.subscribed) == {"md.bar.tq.rb"}
    assert len(orders) == 1
    assert orders[0]["limit_price"] == "3502"
    assert _open_intent(runtime).bar_source == BAR_SOURCE_TQ


async def test_no_final_pauses_new_open_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预期 close 后「宽限 + 2s」仍无 final → 暂停该品种 OPEN；恢复后重评。"""
    monkeypatch.setattr(strategy_core, "in_trading_window", lambda *_a, **_k: True)
    supervisor, flushes, _orders = _prepare(monkeypatch)
    live = _live()
    runtime = create_live_runtime(live.spec, bars={})
    runtime.enable_live()
    signal = _bar(minutes=15, ts=BASE, close="3500")
    runtime.note_bar_source(signal, BAR_SOURCE_TQ)
    runtime.register_bar(signal)
    runtime.on_signal_bar(signal, "s1")
    intent = _open_intent(runtime)
    assert intent.status == "PENDING"

    selector = LiveBarSelector(
        account_id=7,
        grace_seconds=0.0,
        started_at=datetime.now() - timedelta(minutes=30),
    )
    supervisor._live_bar_selectors[live.instance_id] = selector
    await supervisor._watch_live_bar_sources(runtime, live)

    assert runtime.bar_source_blocked_reason("rb") == (strategy_core.BLOCK_BAR_SOURCE_UNAVAILABLE)
    cancelled = {item.intent_key: item for item in runtime.intents}[intent.intent_key]
    assert cancelled.status == "CANCELLED"
    assert cancelled.cancel_reason == strategy_core.BLOCK_BAR_SOURCE_UNAVAILABLE
    assert flushes, "暂停状态变化必须落库"

    # 恢复：最近一根 final 已决策 → 清除阻断、写 DATA_GAP_RECOVERED。
    now = datetime.now().replace(second=0, microsecond=0)
    fresh = _bar(minutes=1, ts=now - timedelta(minutes=1), open_price="3500")
    selection = selector.offer(
        bar=fresh,
        timeframe="1m",
        source=BAR_SOURCE_TQ,
        account_id=None,
        now=now,
    )
    assert selection is not None
    await supervisor._watch_live_bar_sources(runtime, live)

    assert runtime.bar_source_blocked_reason("rb") is None
    assert any(event.event_type == "DATA_GAP_RECOVERED" for event in runtime.events)


async def test_single_missing_final_pauses_open_within_design_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单根 1m final 缺失超过「宽限 + 2s」即暂停，不等 2 个执行周期。"""
    monkeypatch.setattr(strategy_core, "in_trading_window", lambda *_a, **_k: True)
    supervisor, flushes, _orders = _prepare(monkeypatch)
    live = _live()
    runtime = create_live_runtime(live.spec, bars={})
    runtime.enable_live()
    signal = _bar(minutes=15, ts=BASE, close="3500")
    runtime.note_bar_source(signal, BAR_SOURCE_TQ)
    runtime.register_bar(signal)
    runtime.on_signal_bar(signal, "s1")
    intent = _open_intent(runtime)
    assert intent.status == "PENDING"

    # 最后一根 final 收盘 now-68s：下一根 1m 预期 now-8s 收盘，已超过
    # 宽限+2s；旧的 2×执行周期（120s）判据不会触发。
    now = datetime.now()
    selector = LiveBarSelector(account_id=7, grace_seconds=0.0, started_at=now)
    last = _bar(minutes=1, ts=now - timedelta(seconds=128), open_price="3500")
    assert (
        selector.offer(
            bar=last,
            timeframe="1m",
            source=BAR_SOURCE_TQ,
            account_id=None,
            now=now,
        )
        is not None
    )
    supervisor._live_bar_selectors[live.instance_id] = selector

    await supervisor._watch_live_bar_sources(runtime, live)

    assert runtime.bar_source_blocked_reason("rb") == (strategy_core.BLOCK_BAR_SOURCE_UNAVAILABLE)
    assert {item.intent_key: item for item in runtime.intents}[intent.intent_key].status == "CANCELLED"
    assert any(event.event_type == "DATA_GAP" for event in runtime.events)
    assert flushes, "暂停状态变化必须落库"


async def test_live_bar_channels_include_both_sources() -> None:
    """频道契约：LIVE=ctp+tq，SIM=tq，避免回归时丢源/误消费 CTP。"""
    live = _live()
    assert set(strategy_core.StrategySupervisor._live_bar_channels(live, is_live=True)) == {
        "md.bar.ctp.rb",
        "md.bar.tq.rb",
    }
    assert strategy_core.StrategySupervisor._live_bar_channels(live, is_live=False) == ["md.bar.tq.rb"]


async def test_tq_fallback_without_ctp_quote_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宽限回退 TQ 但本账号无可用 CTP 报价：取消执行，绝不发 TQ 价单。"""
    monkeypatch.setattr(strategy_live_bar_source, "LIVE_CTP_BAR_GRACE_SECONDS", 0.0)
    signal_tq = _bar(minutes=15, ts=BASE, close="3500")
    exec_tq = _bar(minutes=1, ts=BASE + timedelta(minutes=16), open_price="3502")
    bus = _ChannelBus(
        [
            ("md.bar.tq.rb", _payload(signal_tq, source="tq")),
            ("md.bar.tq.rb", _payload(exec_tq, source="tq")),
        ]
    )
    supervisor, _flushes, orders = _prepare(monkeypatch, quote_price=None)
    runtime = create_live_runtime(_live().spec, bars={})
    runtime.enable_live()

    await supervisor._consume_live_bars(runtime, _live(), bus)  # type: ignore[arg-type]  # 测试 fake runtime/live 与 supervisor._consume_live_bars 签名类型不符

    assert orders == []
    intent = _open_intent(runtime)
    assert intent.status == "CANCELLED"
    assert intent.cancel_reason == strategy_core.BLOCK_QUOTE_UNAVAILABLE


async def test_tq_fallback_without_ctp_quote_keeps_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TQ 回退价不可用时只取消 OPEN；CLOSE 不得被误取消。"""
    supervisor, _flushes, orders = _prepare(monkeypatch, quote_price=None)
    live = _live()
    runtime = create_live_runtime(live.spec, bars={})
    runtime.enable_live()
    signal = _bar(minutes=15, ts=BASE, close="3500")
    runtime.note_bar_source(signal, BAR_SOURCE_TQ)
    assert runtime.register_bar(signal) is True
    runtime.on_signal_bar(signal, "s1")
    # 预置持仓归属与 CLOSE intent（独立规则，模拟已有持仓的减仓意图）。
    runtime._ownership["rb"] = IrOwnership(
        rule_id="s2",
        contract="rb2510",
        direction="LONG",
        opened_qty=Decimal("1"),
        remaining_qty=Decimal("1"),
        acquired_at=BASE,
    )
    runtime._create_intent(
        action="CLOSE",
        direction="LONG",
        quantity=Decimal("1"),
        symbol="rb",
        rule_id="s2",
        bar=signal,
        tf="15m",
        event_ts=BASE + timedelta(minutes=15),
        reason="test-close",
        contract="rb2510",
    )
    close_intent = next(item for item in runtime.intents if item.action == "CLOSE")
    exec_bar = _bar(minutes=1, ts=BASE + timedelta(minutes=16), open_price="3502")
    bus = _ChannelBus([])
    await supervisor._process_live_bar(
        runtime,
        live,
        bus,
        BarSelection(bar=exec_bar, source=BAR_SOURCE_TQ_FALLBACK),
    )

    results = {item.intent_key: item for item in runtime.intents}
    assert results[close_intent.intent_key].status == "EXECUTING"
    assert results[close_intent.intent_key].status != "CANCELLED"
    assert orders == []
