"""CTP-C：LIVE 策略 bar 选源状态机（CTP 优先/宽限 TQ 回退/迟到/账号隔离）。

纯逻辑测试，不连 Redis/DB；时间全部注入 ``now``，覆盖 5s 宽限边界。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.strategy.live.strategy_live_bar_source import (
    BAR_SOURCE_CTP,
    BAR_SOURCE_TQ,
    BAR_SOURCE_TQ_FALLBACK,
    BarSelection,
    LateSourceDrop,
    LiveBarSelector,
    PendingGrace,
)

BASE = datetime(2026, 1, 5, 9, 0)


def _bar(
    *,
    symbol: str = "rb",
    minutes: int = 1,
    ts: datetime = BASE,
    contract: str = "rb2510",
    close: str = "3500",
    final: bool = True,
    provisional: bool = False,
    partial: bool = False,
) -> Bar:
    value = Decimal(close)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal("100"),
        contract=contract,
        final=final,
        provisional=provisional,
        partial=partial,
    )


def _selector(account_id: int | None = 7) -> LiveBarSelector:
    return LiveBarSelector(account_id=account_id, started_at=BASE)


class TestCtpPriority:
    def test_ctp_final_wins_immediately(self) -> None:
        selector = _selector()
        bar = _bar()
        result = selector.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_CTP,
            account_id=7,
            now=BASE + timedelta(minutes=1),
        )
        assert isinstance(result, BarSelection)
        assert result.source == BAR_SOURCE_CTP
        assert result.bar is bar
        assert selector.poll(BASE + timedelta(minutes=2)) == []

    def test_tq_waits_grace_then_falls_back(self) -> None:
        selector = _selector()
        bar = _bar()
        close_ts = BASE + timedelta(minutes=1)
        pending = selector.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_TQ,
            account_id=None,
            now=close_ts,
        )
        assert isinstance(pending, PendingGrace)
        assert pending.due_at == close_ts + timedelta(seconds=5)
        assert selector.poll(close_ts + timedelta(seconds=4)) == []

        selections = selector.poll(close_ts + timedelta(seconds=5))
        assert [item.source for item in selections] == [BAR_SOURCE_TQ_FALLBACK]
        assert selections[0].is_fallback
        assert selector.last_final_close("rb", "1m") == close_ts
        # 已决策 bar 不再二次决策。
        assert selector.poll(close_ts + timedelta(minutes=1)) == []

    def test_ctp_within_grace_cancels_tq_pending(self) -> None:
        selector = _selector()
        bar = _bar()
        close_ts = BASE + timedelta(minutes=1)
        selector.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_TQ,
            account_id=None,
            now=close_ts,
        )
        result = selector.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_CTP,
            account_id=7,
            now=close_ts + timedelta(seconds=3),
        )
        assert isinstance(result, BarSelection)
        assert result.source == BAR_SOURCE_CTP
        assert selector.poll(close_ts + timedelta(seconds=10)) == []

    def test_zero_grace_falls_back_immediately(self) -> None:
        selector = LiveBarSelector(account_id=7, grace_seconds=0.0, started_at=BASE)
        result = selector.offer(
            bar=_bar(),
            timeframe="1m",
            source=BAR_SOURCE_TQ,
            account_id=None,
            now=BASE + timedelta(minutes=1),
        )
        assert isinstance(result, BarSelection)
        assert result.source == BAR_SOURCE_TQ_FALLBACK


class TestLateSource:
    def test_late_ctp_after_fallback_is_observed_only(self) -> None:
        selector = LiveBarSelector(account_id=7, grace_seconds=0.0, started_at=BASE)
        bar = _bar()
        selector.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_TQ,
            account_id=None,
            now=BASE + timedelta(minutes=1),
        )
        late = selector.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_CTP,
            account_id=7,
            now=BASE + timedelta(minutes=1, seconds=10),
        )
        assert isinstance(late, LateSourceDrop)
        assert late.source == BAR_SOURCE_CTP
        assert late.selected_source == BAR_SOURCE_TQ_FALLBACK
        # 不重评：迟到 CTP 不产生新的 selection。
        assert selector.poll(BASE + timedelta(minutes=2)) == []

    def test_duplicate_ctp_is_ignored(self) -> None:
        selector = _selector()
        bar = _bar()
        first = selector.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_CTP,
            account_id=7,
            now=BASE + timedelta(minutes=1),
        )
        assert isinstance(first, BarSelection)
        assert (
            selector.offer(
                bar=bar,
                timeframe="1m",
                source=BAR_SOURCE_CTP,
                account_id=7,
                now=BASE + timedelta(minutes=1, seconds=1),
            )
            is None
        )

    def test_duplicate_tq_does_not_reset_grace(self) -> None:
        selector = _selector()
        bar = _bar()
        close_ts = BASE + timedelta(minutes=1)
        first = selector.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_TQ,
            account_id=None,
            now=close_ts,
        )
        assert isinstance(first, PendingGrace)
        assert (
            selector.offer(
                bar=bar,
                timeframe="1m",
                source=BAR_SOURCE_TQ,
                account_id=None,
                now=close_ts + timedelta(seconds=3),
            )
            is None
        )
        assert [
            item.source
            for item in selector.poll(close_ts + timedelta(seconds=5))
        ] == [BAR_SOURCE_TQ_FALLBACK]


class TestAccountIsolation:
    def test_other_account_ctp_is_not_consumed(self) -> None:
        selector = _selector(account_id=7)
        bar = _bar()
        assert (
            selector.offer(
                bar=bar,
                timeframe="1m",
                source=BAR_SOURCE_CTP,
                account_id=8,
                now=BASE + timedelta(minutes=1),
            )
            is None
        )
        # 该 ts 未被 B 账号占用：本账号仍可按 TQ 回退决策。
        selector_grace = LiveBarSelector(
            account_id=7, grace_seconds=0.0, started_at=BASE
        )
        selector_grace.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_CTP,
            account_id=8,
            now=BASE + timedelta(minutes=1),
        )
        result = selector_grace.offer(
            bar=bar,
            timeframe="1m",
            source=BAR_SOURCE_TQ,
            account_id=None,
            now=BASE + timedelta(minutes=1),
        )
        assert isinstance(result, BarSelection)
        assert result.source == BAR_SOURCE_TQ_FALLBACK

    def test_unknown_binding_never_consumes_ctp(self) -> None:
        selector = _selector(account_id=None)
        assert (
            selector.offer(
                bar=_bar(),
                timeframe="1m",
                source=BAR_SOURCE_CTP,
                account_id=7,
                now=BASE + timedelta(minutes=1),
            )
            is None
        )


class TestBarGate:
    def test_partial_and_provisional_are_ignored(self) -> None:
        selector = _selector()
        for bar in (
            _bar(final=False),
            _bar(provisional=True),
            _bar(partial=True),
        ):
            assert (
                selector.offer(
                    bar=bar,
                    timeframe="1m",
                    source=BAR_SOURCE_CTP,
                    account_id=7,
                    now=BASE + timedelta(minutes=1),
                )
                is None
            )

    def test_aware_ts_is_rejected(self) -> None:
        aware_bar = _bar(ts=BASE.replace(tzinfo=ZoneInfo("Asia/Shanghai")))
        selector = _selector()
        assert (
            selector.offer(
                bar=aware_bar,
                timeframe="1m",
                source=BAR_SOURCE_CTP,
                account_id=7,
                now=BASE + timedelta(minutes=1),
            )
            is None
        )


def _plan() -> dict[str, object]:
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


def _ir() -> dict[str, object]:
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


def test_ir_intent_carries_bar_source() -> None:
    """CTP-C：选源器登记的来源随 IR intent 投影到 LiveIntent。"""
    from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
        create_live_runtime,
        load_live_spec,
    )

    spec = load_live_spec(
        instance_id="si-bar-source",
        kind="IR",
        plan=_plan(),
        ir=_ir(),
        initial_capital=Decimal("1000000"),
    )
    runtime = create_live_runtime(spec, bars={})
    signal = _bar(minutes=15)
    runtime.note_bar_source(signal, BAR_SOURCE_TQ_FALLBACK)
    assert runtime.register_bar(signal) is True
    runtime.on_signal_bar(signal, "s1")
    intents = [item for item in runtime.intents if item.action == "OPEN"]
    assert len(intents) == 1
    assert intents[0].bar_source == BAR_SOURCE_TQ_FALLBACK


def test_ir_export_snapshot_carries_bar_observability() -> None:
    """CTP-E：运行态快照带最近 bar 来源/时间与 bar 源阻断原因（供 state API）。"""
    from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
        create_live_runtime,
        load_live_spec,
    )

    spec = load_live_spec(
        instance_id="si-snapshot-observability",
        kind="IR",
        plan=_plan(),
        ir=_ir(),
        initial_capital=Decimal("1000000"),
    )
    runtime = create_live_runtime(spec, bars={})
    signal = _bar(minutes=15)
    runtime.note_bar_source(signal, BAR_SOURCE_TQ_FALLBACK)
    assert runtime.register_bar(signal) is True
    runtime.on_signal_bar(signal, "s1")
    assert runtime.set_bar_source_blocked("rb", "BAR_SOURCE_UNAVAILABLE") is True

    state = next(
        item for item in runtime.export_snapshot().states if item.symbol == "rb"
    )
    assert state.last_bar_source == BAR_SOURCE_TQ_FALLBACK
    assert state.last_bar_ts == signal.ts
    assert state.bar_blocked_reason == "BAR_SOURCE_UNAVAILABLE"



def test_intent_book_records_bar_source() -> None:
    """CTP-C：CODE intent book 创建时保留来源。"""
    from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
        LiveIntentBook,
    )

    book = LiveIntentBook(
        instance_id="si-book-source",
        account_id=7,
        execution_timeframe="1m",
        execution_opens={"rb": [BASE, BASE + timedelta(minutes=1)]},
        emit=lambda *_args, **_kwargs: None,
    )
    intent = book.create(
        rule_id="s1",
        symbol="rb",
        contract="rb2510",
        action="OPEN",
        direction="LONG",
        quantity=Decimal("1"),
        signal_bar_close_ts=BASE,
        signal_bar_close=Decimal("3500"),
        signal_timeframe="15m",
        reason="test",
        bar_source=BAR_SOURCE_CTP,
    )
    assert intent.bar_source == BAR_SOURCE_CTP


_CODE_OPEN_SOURCE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
)


def _live_runtime(*, kind: str, instance_id: str):
    from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
        create_live_runtime,
        load_live_spec,
    )

    plan = _plan()
    if kind == "CODE":
        plan["source"] = "custom_code"
    spec = load_live_spec(
        instance_id=instance_id,
        kind=kind,
        plan=plan,
        ir=_ir() if kind == "IR" else None,
        source_code=_CODE_OPEN_SOURCE if kind == "CODE" else None,
        code_entrypoints={"s1": "S"} if kind == "CODE" else None,
        initial_capital=Decimal("1000000"),
    )
    return create_live_runtime(spec, bars={})


def _bar_source_missing_events(runtime: object) -> list[object]:
    return [
        event
        for event in runtime.events  # type: ignore[attr-defined]
        if event.event_type == "INTENT_REJECTED"
        and event.payload.get("error_code") == "BAR_SOURCE_MISSING"
    ]


def test_live_ir_open_without_bar_source_is_rejected() -> None:
    """LIVE IR 开仓缺少 bar_source → INTENT_REJECTED，不创建 intent。"""
    runtime = _live_runtime(kind="IR", instance_id="si-missing-source-ir")
    runtime.enable_live()
    signal = _bar(minutes=15)
    assert runtime.register_bar(signal) is True
    runtime.on_signal_bar(signal, "s1")

    assert not [item for item in runtime.intents if item.action == "OPEN"]
    assert len(_bar_source_missing_events(runtime)) == 1


def test_live_code_open_without_bar_source_is_rejected() -> None:
    """LIVE CODE 开仓缺少 bar_source → INTENT_REJECTED，不创建 intent。"""
    runtime = _live_runtime(kind="CODE", instance_id="si-missing-source-code")
    runtime.enable_live()
    signal = _bar(minutes=15)
    assert runtime.register_bar(signal) is True
    runtime.on_signal_bar(signal, "s1")

    assert not [item for item in runtime.intents if item.action == "OPEN"]
    assert len(_bar_source_missing_events(runtime)) == 1
