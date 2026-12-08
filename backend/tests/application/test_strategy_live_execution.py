"""B8-C2：live 执行窗口、回执回写、ownership 与重启恢复。

只覆盖纯内存运行时与命令构造；不启动 supervisor、不连接 Redis/DB。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.execution.projections import DerivedPosition
from futures_trading.trading.application.strategy.live.strategy_live_bar_source import (
    BAR_SOURCE_TQ,
)
from futures_trading.trading.application.strategy.live.strategy_live_execution import (
    build_order_payload,
    is_shfe_like_contract,
    parse_order_status,
    split_close_plans_for_intent,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    CodeLiveRuntime,
    IrLiveRuntime,
    LiveIntent,
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.domain.model.order import Offset
from futures_trading.trading.infrastructure.market_data.bar_aggregation import next_interval_open

BASE = datetime(2026, 1, 5, 9, 0)


def _bar(
    symbol: str,
    minutes: int,
    ts: datetime,
    price: str,
    *,
    volume: str = "100",
    final: bool | None = True,
    provisional: bool = False,
) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=Price(value),
        high=Price(value + Decimal("5")),
        low=Price(value - Decimal("5")),
        close=Price(value),
        volume=Quantity(Decimal(volume)),
        contract=f"{symbol}2510",
        final=final,
        provisional=provisional,
    )


def _exec_bars(symbol: str = "rb", count: int = 40) -> list[Bar]:
    return [
        _bar(symbol, 1, BASE + timedelta(minutes=index), str(3500 + index))
        for index in range(count)
    ]


def _condition(*, cmp: str = "GT", value: str = "0") -> dict[str, Any]:
    return {
        "op": "CMP",
        "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
        "cmp": cmp,
        "right": {"kind": "CONST", "value": value},
    }


def _plan(symbols: list[str] | None = None, rule_ids: list[str] | None = None) -> dict[str, Any]:
    symbols = symbols or ["rb"]
    rule_ids = rule_ids or ["s1"]
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": rule_id,
                "name": rule_id,
                "summary": f"规则 {rule_id}",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
            for rule_id in rule_ids
        ],
    }


def _rule(
    rule_id: str = "s1",
    *,
    actions: list[dict[str, Any]] | None = None,
    state_machine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "id": rule_id,
        "enabled": True,
        "timeframes": ["15m"],
        "evaluate_on": ["15m"],
        "conditions": _condition(),
        "actions": actions
        if actions is not None
        else [{"type": "OPEN", "direction": "LONG", "lots": 1}],
        "execution": {"mode": "next_open"},
        "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
        "params": {},
    }
    if state_machine is not None:
        rule["state_machine"] = state_machine
        rule["actions"] = []
    return rule


def _ir(rules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": rules or [_rule()],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


def _runtime(
    *,
    rule: dict[str, Any] | None = None,
    bars: dict[tuple[str, str], list[Bar]] | None = None,
) -> IrLiveRuntime:
    spec = load_live_spec(
        instance_id="si-c2",
        kind="IR",
        plan=_plan(),
        ir=_ir([rule or _rule()]),
        initial_capital=Decimal("1000000"),
    )
    runtime = create_live_runtime(spec, bars=bars or {})
    assert isinstance(runtime, IrLiveRuntime)
    runtime.enable_live()
    return runtime


def _open_pending(runtime: IrLiveRuntime, signal: Bar) -> Any:
    runtime.register_bar(signal)
    runtime.note_bar_source(signal, BAR_SOURCE_TQ)
    runtime.on_signal_bar(signal, "s1")
    pending = runtime.pending_intents
    assert pending, "预期产生 PENDING OPEN intent"
    return pending[0]


class TestExecutionWindow:
    def test_executes_only_on_next_execution_bar_open(self) -> None:
        execution = _exec_bars(count=40)
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        intent = _open_pending(runtime, signal)
        assert intent.execution_open_ts == BASE + timedelta(minutes=16)

        before = next(bar for bar in execution if bar.ts == BASE + timedelta(minutes=15))
        assert runtime.execution_window(before) == ()

        bar = next(bar for bar in execution if bar.ts == intent.execution_open_ts)
        runtime.register_bar(bar)
        handed = runtime.execution_window(bar)
        assert [item.intent_key for item in handed] == [intent.intent_key]
        assert handed[0].status == "EXECUTING"
        assert runtime.pending_intents == ()

        # 同一根 final bar 重投/重复驱动不得二次执行。
        assert runtime.execution_window(bar) == ()

        payload = build_order_payload(
            handed[0], account_id=7, limit_price=Decimal(bar.open)
        )
        assert len(str(payload["signal_id"])) <= 32
        assert payload["signal_id"] == intent.intent_id
        assert payload["offset"] == "OPEN"
        assert payload["limit_price"] == str(bar.open)
        assert payload["instance_id"] == "si-c2"
        assert payload["account_id"] == 7
        assert str(payload["quantity"]) == "1"

    def test_live_predicts_next_open_without_future_bars(self) -> None:
        """生产流没有未来执行 bar：按 session 预测下一根，而不是取消。"""
        history = [
            bar for bar in _exec_bars(count=16)
        ]
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(
            bars={("rb", "15m"): [signal], ("rb", "1m"): history}
        )
        intent = _open_pending(runtime, signal)
        assert intent.status == "PENDING"
        assert intent.execution_open_ts == BASE + timedelta(minutes=16)

    def test_provisional_execution_bar_is_never_handed_and_expires(self) -> None:
        execution = _exec_bars(count=40)
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        intent = _open_pending(runtime, signal)
        provisional = _bar(
            "rb",
            1,
            intent.execution_open_ts,
            "3600",
            provisional=True,
        )
        assert runtime.register_bar(provisional) is False
        assert runtime.execution_window(provisional) == ()
        # 下一根 final bar 越过窗口 → 立即取消，不追价到第二根。
        later = _bar("rb", 1, intent.execution_open_ts + timedelta(minutes=2), "3601")
        runtime.advance_to(later.ts + timedelta(minutes=1))
        cancelled = runtime.intents[0]
        assert cancelled.status == "CANCELLED"
        assert cancelled.cancel_reason == "EXECUTION_BAR_MISSING"

    def test_untradable_bar_cancels_without_command(self) -> None:
        execution = _exec_bars(count=40)
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        intent = _open_pending(runtime, signal)
        dead = _bar(
            "rb", 1, intent.execution_open_ts, "3500", volume="0"
        )
        runtime.register_bar(dead)
        assert runtime.execution_window(dead) == ()
        assert runtime.intents[0].status == "CANCELLED"
        assert runtime.intents[0].cancel_reason == "MARKET_NOT_TRADABLE"

    def test_requested_fill_then_reject_updates_intent_and_event(self) -> None:
        execution = _exec_bars(count=40)
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        intent = _open_pending(runtime, signal)
        bar = next(bar for bar in execution if bar.ts == intent.execution_open_ts)
        runtime.register_bar(bar)
        handed = runtime.execution_window(bar)[0]
        ts = bar.ts + timedelta(minutes=1)
        rejected = runtime.apply_execution_reject(
            handed.intent_key, reason="RISK_MARGIN_LIMIT", ts=ts
        )
        assert rejected is not None
        assert rejected.status == "REJECTED"
        assert rejected.error_code == "RISK_MARGIN_LIMIT"
        assert runtime.ownership_view == {}
        event = runtime.events[-1]
        assert event.event_type == "INTENT_REJECTED"
        assert event.payload["error_code"] == "RISK_MARGIN_LIMIT"


class TestOwnership:
    def _machine_rule(self) -> dict[str, Any]:
        machine = {
            "initial": "FLAT",
            "states": {
                "FLAT": {
                    "on": [
                        {
                            "to": "LONG",
                            "when": _condition(cmp="GT", value="3000"),
                            "actions": [
                                {"type": "OPEN", "direction": "LONG", "lots": 1}
                            ],
                        }
                    ]
                },
                "LONG": {
                    "on": [
                        {
                            "to": "FLAT",
                            "when": _condition(cmp="LT", value="3000"),
                            "actions": [{"type": "CLOSE", "scope": "rule"}],
                        }
                    ]
                },
            },
        }
        return _rule(state_machine=machine)

    def test_open_fill_acquires_then_close_to_zero_releases(self) -> None:
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "2900")
        execution = _exec_bars(count=60)
        runtime = _runtime(
            rule=self._machine_rule(),
            bars={
                ("rb", "15m"): [first, second],
                ("rb", "1m"): execution,
            },
        )
        open_intent = _open_pending(runtime, first)
        open_bar = next(
            bar for bar in execution if bar.ts == open_intent.execution_open_ts
        )
        runtime.register_bar(open_bar)
        handed = runtime.execution_window(open_bar)[0]
        runtime.apply_execution_fill(
            handed.intent_key,
            quantity=Decimal("1"),
            ts=open_bar.ts + timedelta(minutes=1),
        )
        ownership = runtime.ownership_view["rb"]
        assert ownership.rule_id == "s1"
        assert ownership.remaining_qty == Decimal("1")

        runtime.register_bar(second)
        runtime.note_bar_source(second, BAR_SOURCE_TQ)
        runtime.on_signal_bar(second, "s1")
        close_intent = runtime.pending_intents[0]
        assert close_intent.action == "CLOSE"
        close_bar = next(
            bar for bar in execution if bar.ts == close_intent.execution_open_ts
        )
        runtime.register_bar(close_bar)
        close_handed = runtime.execution_window(close_bar)[0]
        runtime.apply_execution_fill(
            close_handed.intent_key,
            quantity=Decimal("0.4"),
            ts=close_bar.ts + timedelta(minutes=1),
            complete=False,
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")
        runtime.apply_execution_fill(
            close_handed.intent_key,
            quantity=Decimal("1"),
            ts=close_bar.ts + timedelta(minutes=2),
            complete=True,
        )
        assert runtime.ownership_view == {}
        assert any(
            event.event_type == "OWNERSHIP_RELEASED"
            and event.payload["release_reason"] == "FLAT"
            for event in runtime.events
        )

    def test_other_rule_cannot_open_while_ownership_held(self) -> None:
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "3600")
        execution = _exec_bars(count=60)
        rules = [_rule("s1"), _rule("s2")]
        spec = load_live_spec(
            instance_id="si-c2",
            kind="IR",
            plan=_plan(rule_ids=["s1", "s2"]),
            ir=_ir(rules),
            initial_capital=Decimal("1000000"),
        )
        runtime = create_live_runtime(
            spec,
            bars={("rb", "15m"): [first, second], ("rb", "1m"): execution},
        )
        assert isinstance(runtime, IrLiveRuntime)
        runtime.enable_live()
        runtime.register_bar(first)
        runtime.note_bar_source(first, BAR_SOURCE_TQ)
        runtime.on_signal_bar(first, "s1")
        open_intent = runtime.pending_intents[0]
        open_bar = next(
            bar for bar in execution if bar.ts == open_intent.execution_open_ts
        )
        runtime.register_bar(open_bar)
        handed = runtime.execution_window(open_bar)[0]
        runtime.apply_execution_fill(
            handed.intent_key, quantity=Decimal("1"), ts=open_bar.ts
        )

        runtime.register_bar(second)
        runtime.note_bar_source(second, BAR_SOURCE_TQ)
        runtime.on_signal_bar(second, "s1")
        runtime.note_bar_source(second, BAR_SOURCE_TQ)
        runtime.on_signal_bar(second, "s2")
        opens = [
            intent
            for intent in runtime.intents
            if intent.action == "OPEN" and intent.status in ("PENDING", "EXECUTING")
        ]
        assert opens == []
        blocked = [
            event
            for event in runtime.events
            if event.event_type == "POSITION_HELD_BLOCKED"
            and event.rule_id == "s2"
        ]
        assert blocked
        assert blocked[-1].payload["owner_rule"] == "s1"


class TestExternalPosition:
    def test_external_position_blocks_open(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=40)
        runtime = _runtime(
            bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        runtime.set_external_positions({"rb"})
        runtime.register_bar(signal)
        runtime.note_bar_source(signal, BAR_SOURCE_TQ)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.pending_intents == ()
        assert any(
            event.event_type == "EXTERNAL_POSITION_BLOCKED"
            for event in runtime.events
        )


class TestRestart:
    def test_restart_does_not_repeat_open_or_execute_stale_window(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=40)
        bars = {("rb", "15m"): [signal], ("rb", "1m"): execution}
        first = _runtime(bars=bars)
        intent = _open_pending(first, signal)
        bar = next(bar for bar in execution if bar.ts == intent.execution_open_ts)
        first.register_bar(bar)
        handed = first.execution_window(bar)[0]
        first.apply_execution_fill(handed.intent_key, quantity=Decimal("1"), ts=bar.ts)
        snapshot = first.export_snapshot()

        restarted = _runtime(bars=bars)
        restarted.restore_snapshot(snapshot)
        restarted.complete_recovery()
        assert restarted.pending_intents == ()
        assert restarted.ownership_view["rb"].rule_id == "s1"

        # 重启后重投同一执行 bar：没有 PENDING，不得再次发单/成交。
        restarted.register_bar(bar)
        assert restarted.execution_window(bar) == ()

        # 新信号仍受 ownership 独占约束，不得重复开仓。
        later = _bar("rb", 15, BASE + timedelta(minutes=15), "3600")
        restarted.register_bar(later)
        restarted.note_bar_source(later, BAR_SOURCE_TQ)
        restarted.on_signal_bar(later, "s1")
        assert restarted.pending_intents == ()
        assert any(
            event.event_type == "POSITION_HELD_BLOCKED"
            for event in restarted.events
        )


class TestCodeRuntimeExecution:
    CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
    )

    def test_code_intent_handed_once_and_fill_updates_ownership(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=40)
        spec = load_live_spec(
            instance_id="si-code-c2",
            kind="CODE",
            plan={**_plan(), "source": "custom_code"},
            source_code=self.CODE,
            code_entrypoints={"s1": "S"},
            initial_capital=Decimal("1000000"),
        )
        runtime = create_live_runtime(
            spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        assert isinstance(runtime, CodeLiveRuntime)
        runtime.enable_live()
        runtime.register_bar(signal)
        runtime.note_bar_source(signal, BAR_SOURCE_TQ)
        runtime.on_signal_bar(signal, "s1")
        intent = runtime.pending_intents[0]
        bar = next(bar for bar in execution if bar.ts == intent.execution_open_ts)
        runtime.register_bar(bar)
        handed = runtime.execution_window(bar)
        assert len(handed) == 1 and handed[0].status == "EXECUTING"
        assert runtime.execution_window(bar) == ()
        runtime.apply_execution_fill(
            handed[0].intent_key, quantity=Decimal("1"), ts=bar.ts
        )
        assert runtime.ownership_view["rb"].rule_id == "s1"


class TestCodeCloseDedup:
    """C2：CODE 路径同样要在 PENDING/EXECUTING/UNKNOWN 三态阻断重复 CLOSE。"""

    CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        pos = ctx.position(bar.symbol)\n"
        "        if pos is None or pos.is_flat:\n"
        "            ctx.open(bar.symbol, \"LONG\", lots=1)\n"
        "        else:\n"
        "            ctx.close(bar.symbol)\n"
    )

    def test_active_close_in_all_states_blocks_repeat(self) -> None:
        signal_open = _bar("rb", 15, BASE, "3500")
        signal_close = _bar("rb", 15, BASE + timedelta(minutes=15), "3400")
        execution = _exec_bars(count=90)
        spec = load_live_spec(
            instance_id="si-code-dedup",
            kind="CODE",
            plan={**_plan(), "source": "custom_code"},
            source_code=self.CODE,
            code_entrypoints={"s1": "S"},
            initial_capital=Decimal("1000000"),
        )
        runtime = create_live_runtime(
            spec,
            bars={
                ("rb", "15m"): [signal_open, signal_close],
                ("rb", "1m"): execution,
            },
        )
        assert isinstance(runtime, CodeLiveRuntime)
        runtime.enable_live()

        # 第一根信号：无持仓 → 开仓；执行窗口成交后建立 ownership。
        runtime.register_bar(signal_open)
        runtime.note_bar_source(signal_open, BAR_SOURCE_TQ)
        runtime.on_signal_bar(signal_open, "s1")
        open_intent = runtime.pending_intents[0]
        open_bar = next(
            bar for bar in execution if bar.ts == open_intent.execution_open_ts
        )
        runtime.register_bar(open_bar)
        handed = runtime.execution_window(open_bar)
        assert len(handed) == 1 and handed[0].status == "EXECUTING"
        runtime.apply_execution_fill(
            handed[0].intent_key, quantity=Decimal("1"), ts=open_bar.ts
        )

        # 第二根信号：有持仓 → CLOSE，处于 PENDING。
        runtime.register_bar(signal_close)
        runtime.note_bar_source(signal_close, BAR_SOURCE_TQ)
        runtime.on_signal_bar(signal_close, "s1")
        closes = [intent for intent in runtime.intents if intent.action == "CLOSE"]
        assert len(closes) == 1 and closes[0].status == "PENDING"
        close_intent = closes[0]

        def trigger_close(offset_minutes: int) -> None:
            bar = _bar(
                "rb", 15, BASE + timedelta(minutes=offset_minutes), "3300"
            )
            runtime.register_bar(bar)
            runtime.note_bar_source(bar, BAR_SOURCE_TQ)
            runtime.on_signal_bar(bar, "s1")

        def assert_blocked(status: str) -> None:
            closes_now = [
                intent for intent in runtime.intents if intent.action == "CLOSE"
            ]
            assert len(closes_now) == 1
            assert closes_now[0].intent_key == close_intent.intent_key
            assert closes_now[0].status == status
            blocked = [
                event
                for event in runtime.events
                if event.event_type == "CLOSE_IN_FLIGHT"
            ]
            assert blocked
            assert blocked[-1].payload["owner_intent_key"] == close_intent.intent_key
            assert blocked[-1].payload["owner_status"] == status

        # PENDING：再次信号不得新建 CLOSE。
        trigger_close(30)
        assert_blocked("PENDING")

        # EXECUTING：执行窗口交出后仍阻断。
        close_bar = next(
            bar for bar in execution if bar.ts == close_intent.execution_open_ts
        )
        runtime.register_bar(close_bar)
        handed_close = runtime.execution_window(close_bar)
        assert [intent.intent_key for intent in handed_close] == [
            close_intent.intent_key
        ]
        assert handed_close[0].status == "EXECUTING"
        runtime.attach_order(
            close_intent.intent_key, "close-leg-1", ts=close_bar.ts
        )
        trigger_close(45)
        assert_blocked("EXECUTING")

        # UNKNOWN：确认超时后仍阻断，避免重复平仓。
        expired = runtime.expire_order_acks(
            close_bar.ts + timedelta(minutes=30), 300
        )
        assert [intent.intent_key for intent in expired] == [close_intent.intent_key]
        assert expired[0].status == "UNKNOWN"
        trigger_close(60)
        assert_blocked("UNKNOWN")


class TestOrderStatusParsing:
    def test_error_and_filled(self) -> None:
        error = parse_order_status(
            {
                "signal_id": "key-1",
                "status": "ERROR",
                "msg": "R-10 超限",
            }
        )
        assert error is not None
        assert error.signal_id == "key-1"
        assert error.is_reject
        assert error.error_code == "R-10 超限"

        filled = parse_order_status(
            {
                "signal_id": "key-2",
                "status": "FILLED",
                "filled": "2",
            }
        )
        assert filled is not None
        assert filled.signal_id == "key-2"
        assert filled.complete
        assert filled.filled == Decimal("2")
        assert parse_order_status({"status": "FILLED"}) is None


class TestNextIntervalOpen:
    def test_next_bar_open_respects_sessions(self) -> None:
        assert next_interval_open("rb", datetime(2026, 1, 5, 9, 15), 1) == datetime(
            2026, 1, 5, 9, 16
        )
        # 10:15 小节休息不是开盘；下一根 10:30。
        assert next_interval_open("rb", datetime(2026, 1, 5, 10, 15), 1) == datetime(
            2026, 1, 5, 10, 30
        )
        # 日盘收盘后进入夜盘 21:00。
        assert next_interval_open("rb", datetime(2026, 1, 5, 14, 59), 1) == datetime(
            2026, 1, 5, 21, 0
        )
        # 15m 网格。
        assert next_interval_open("rb", datetime(2026, 1, 5, 9, 5), 15) == datetime(
            2026, 1, 5, 9, 15
        )

    def test_cffex_auction_aligns_to_0930(self) -> None:
        assert next_interval_open("IF", datetime(2026, 1, 5, 9, 25), 1) == datetime(
            2026, 1, 5, 9, 30
        )

    def test_unknown_symbol_fails_closed(self) -> None:
        assert next_interval_open("zz", datetime(2026, 1, 5, 9, 0), 1) is None

    def test_aware_datetime_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="naive"):
            next_interval_open("rb", datetime(2026, 1, 5, 9, 0, tzinfo=UTC), 1)


def _live_intent(
    *,
    action: str = "OPEN",
    direction: str = "LONG",
    quantity: str = "1",
    contract: str = "rb2510",
    symbol: str = "rb",
    stop_loss_price: str | None = None,
    take_profit_price: str | None = None,
) -> LiveIntent:
    return LiveIntent(
        intent_id="intent-c2-0001",
        intent_key="key-c2-0001",
        instance_id="si-c2",
        account_id=7,
        rule_id="s1",
        symbol=symbol,
        contract=contract,
        action=action,
        direction=direction,
        quantity=Decimal(quantity),
        quantity_mode="RISK" if action == "OPEN" else "ALL",
        requested_lots=None,
        signal_bar_close_ts=BASE,
        signal_bar_close=Decimal("3500"),
        signal_timeframe="15m",
        execution_timeframe="1m",
        execution_open_ts=BASE + timedelta(minutes=1),
        status="EXECUTING",
        stop_loss_price=(
            Decimal(stop_loss_price) if stop_loss_price is not None else None
        ),
        take_profit_price=(
            Decimal(take_profit_price) if take_profit_price is not None else None
        ),
    )


def _position(direction: str, today: str, yesterday: str) -> DerivedPosition:
    total = Decimal(today) + Decimal(yesterday)
    return DerivedPosition(
        instance_id="broker",
        contract="rb2510",
        symbol="rb",
        direction=direction,
        quantity=total,
        today_quantity=Decimal(today),
        yesterday_quantity=Decimal(yesterday),
        avg_price=None,
    )


class TestClosePayloadDirection:
    """P0-1：平仓报单方向必须与持仓相反（与回测/CTP 一致）。"""

    def test_open_long_keeps_long_direction(self) -> None:
        payload = build_order_payload(
            _live_intent(action="OPEN", direction="LONG"),
            account_id=7,
            limit_price=Decimal("3500"),
        )
        assert payload["direction"] == "LONG"
        assert payload["offset"] == "OPEN"

    def test_close_long_sends_short(self) -> None:
        payload = build_order_payload(
            _live_intent(action="CLOSE", direction="LONG"),
            account_id=7,
            limit_price=Decimal("3500"),
        )
        assert payload["direction"] == "SHORT"
        assert payload["offset"] == "CLOSE"

    def test_close_short_sends_long(self) -> None:
        payload = build_order_payload(
            _live_intent(action="CLOSE", direction="SHORT"),
            account_id=7,
            limit_price=Decimal("3500"),
        )
        assert payload["direction"] == "LONG"

    def test_open_payload_carries_protection_prices(self) -> None:
        """CODE open 的绝对止损/止盈必须进入 trade.order（成交后建保护单）。"""
        payload = build_order_payload(
            _live_intent(
                action="OPEN",
                stop_loss_price="3400",
                take_profit_price="3600",
            ),
            account_id=7,
            limit_price=Decimal("3500"),
        )
        assert payload["stop_loss_price"] == "3400"
        assert payload["take_profit_price"] == "3600"

    def test_offset_and_quantity_override_for_shfe_legs(self) -> None:
        payload = build_order_payload(
            _live_intent(action="CLOSE", direction="LONG", quantity="2"),
            account_id=7,
            limit_price=Decimal("3500"),
            offset=Offset.CLOSE_YESTERDAY,
            quantity=Decimal("1"),
        )
        assert payload["direction"] == "SHORT"
        assert payload["offset"] == "CLOSE_YESTERDAY"
        assert payload["quantity"] == "1"


class TestShfeCloseSplit:
    """P0-2：SHFE 平仓按柜台今昨拆分；明细不足返回空（调用方必须 fail-closed）。"""

    def test_shfe_splits_yesterday_then_today(self) -> None:
        intent = _live_intent(action="CLOSE", direction="LONG", quantity="2")
        plans = split_close_plans_for_intent(
            intent,
            [_position("LONG", today="1", yesterday="1")],
            is_shfe=True,
        )
        assert [(plan.offset, plan.quantity) for plan in plans] == [
            (Offset.CLOSE_YESTERDAY, Decimal("1")),
            (Offset.CLOSE_TODAY, Decimal("1")),
        ]

    def test_shfe_only_today_never_sends_yesterday(self) -> None:
        intent = _live_intent(action="CLOSE", direction="SHORT", quantity="1")
        plans = split_close_plans_for_intent(
            intent,
            [_position("SHORT", today="1", yesterday="0")],
            is_shfe=True,
        )
        assert [(plan.offset, plan.quantity) for plan in plans] == [
            (Offset.CLOSE_TODAY, Decimal("1"))
        ]

    def test_insufficient_broker_position_returns_empty(self) -> None:
        intent = _live_intent(action="CLOSE", direction="LONG", quantity="2")
        plans = split_close_plans_for_intent(
            intent,
            [_position("LONG", today="0", yesterday="1")],
            is_shfe=True,
        )
        assert plans == []

    def test_no_position_detail_returns_empty(self) -> None:
        intent = _live_intent(action="CLOSE", direction="LONG", quantity="1")
        assert split_close_plans_for_intent(intent, [], is_shfe=True) == []

    def test_non_shfe_uses_single_close(self) -> None:
        intent = _live_intent(
            action="CLOSE", direction="LONG", quantity="1", contract="IF2512", symbol="IF"
        )
        plans = split_close_plans_for_intent(
            intent,
            [
                DerivedPosition(
                    instance_id="broker",
                    contract="IF2512",
                    symbol="IF",
                    direction="LONG",
                    quantity=Decimal("1"),
                    today_quantity=Decimal("1"),
                    yesterday_quantity=Decimal("0"),
                    avg_price=None,
                )
            ],
            is_shfe=False,
        )
        assert [(plan.offset, plan.quantity) for plan in plans] == [
            (Offset.CLOSE, Decimal("1"))
        ]

    def test_contract_exchange_detection(self) -> None:
        assert is_shfe_like_contract("rb", "rb2510") is True
        assert is_shfe_like_contract("IF", "IF2512") is False
        # 元数据缺失 fail-closed：按 SHFE 处理，仍需今昨快照。
        assert is_shfe_like_contract("zz", "zz9999") is True


class TestOrderFillBackfill:
    """P0-3：LIMIT 挂单未立即成交不得永久 EXECUTING；按 order_id 累计回填。"""

    def _executing_open(self) -> tuple[IrLiveRuntime, Any, Bar]:
        execution = _exec_bars(count=40)
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        intent = _open_pending(runtime, signal)
        bar = next(bar for bar in execution if bar.ts == intent.execution_open_ts)
        runtime.register_bar(bar)
        handed = runtime.execution_window(bar)[0]
        return runtime, handed, bar

    def test_resting_limit_then_fill_executes(self) -> None:
        runtime, handed, bar = self._executing_open()
        runtime.attach_order(handed.intent_key, "si-c2-order-1", ts=bar.ts)
        # trade_gateway 对未立即成交的 LIMIT 返回 PARTIAL(filled=0)：保持 EXECUTING。
        runtime.apply_order_fill(
            handed.intent_key,
            order_id="si-c2-order-1",
            cumulative=Decimal("0"),
            ts=bar.ts,
            complete=False,
        )
        assert runtime.intents[0].status == "EXECUTING"
        assert runtime.ownership_view == {}
        # 挂单后成交（trade.fill）：累计 1 → 成交 + ownership 建立。
        runtime.apply_order_terminal(
            handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=bar.ts + timedelta(minutes=1),
            order_id="si-c2-order-1",
        )
        assert runtime.intents[0].status == "EXECUTED"
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")

    def test_cancel_after_partial_fill_keeps_filled_portion(self) -> None:
        runtime, handed, bar = self._executing_open()
        runtime.attach_order(handed.intent_key, "si-c2-order-1", ts=bar.ts)
        runtime.apply_order_fill(
            handed.intent_key,
            order_id="si-c2-order-1",
            cumulative=Decimal("0.4"),
            ts=bar.ts,
            complete=False,
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.4")
        runtime.apply_order_terminal(
            handed.intent_key,
            status="CANCELLED",
            cumulative=Decimal("0.4"),
            ts=bar.ts + timedelta(minutes=1),
            order_id="si-c2-order-1",
        )
        intent = runtime.intents[0]
        assert intent.status == "CANCELLED"
        assert intent.cancel_reason == "ORDER_CANCELLED"
        # 已成交部分保留，不因撤单抹掉 ownership。
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.4")

    def test_ack_timeout_marks_unknown_and_late_fill_still_executes(self) -> None:
        runtime, handed, bar = self._executing_open()
        runtime.attach_order(handed.intent_key, "si-c2-order-1", ts=bar.ts)
        runtime.apply_order_fill(
            handed.intent_key,
            order_id="si-c2-order-1",
            cumulative=Decimal("0"),
            ts=bar.ts,
            complete=False,
        )
        expired = runtime.expire_order_acks(
            bar.ts + timedelta(seconds=301), 300
        )
        assert [item.status for item in expired] == ["UNKNOWN"]
        assert runtime.intents[0].status == "UNKNOWN"
        assert any(
            event.event_type == "INTENT_UNKNOWN" for event in runtime.events
        )
        # UNKNOWN 不伪造成交；迟到成交仍能推进为 EXECUTED。
        runtime.apply_order_terminal(
            handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=bar.ts + timedelta(seconds=400),
            order_id="si-c2-order-1",
        )
        assert runtime.intents[0].status == "EXECUTED"
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")

    def test_two_legs_aggregate_cumulative_and_release_flat(self) -> None:
        execution = _exec_bars(count=60)
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "2900")
        runtime = _runtime(
            rule=_TestMachineRule.machine_rule(),
            bars={("rb", "15m"): [first, second], ("rb", "1m"): execution},
        )
        open_intent = _open_pending(runtime, first)
        open_bar = next(
            bar for bar in execution if bar.ts == open_intent.execution_open_ts
        )
        runtime.register_bar(open_bar)
        open_handed = runtime.execution_window(open_bar)[0]
        runtime.attach_order(open_handed.intent_key, "open-1", ts=open_bar.ts)
        runtime.apply_order_terminal(
            open_handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=open_bar.ts,
            order_id="open-1",
        )
        runtime.register_bar(second)
        runtime.note_bar_source(second, BAR_SOURCE_TQ)
        runtime.on_signal_bar(second, "s1")
        close_intent = runtime.pending_intents[0]
        close_bar = next(
            bar for bar in execution if bar.ts == close_intent.execution_open_ts
        )
        runtime.register_bar(close_bar)
        close_handed = runtime.execution_window(close_bar)[0]
        # SHFE 平仓拆两腿：昨 1 + 今 0（这里只验证两腿累计聚合，不重复开仓）。
        runtime.attach_order(close_handed.intent_key, "close-today", ts=close_bar.ts)
        runtime.attach_order(close_handed.intent_key, "close-yday", ts=close_bar.ts)
        runtime.apply_order_terminal(
            close_handed.intent_key,
            status="FILLED",
            cumulative=Decimal("0.5"),
            ts=close_bar.ts,
            order_id="close-today",
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.5")
        runtime.apply_order_terminal(
            close_handed.intent_key,
            status="FILLED",
            cumulative=Decimal("0.5"),
            ts=close_bar.ts,
            order_id="close-yday",
        )
        assert runtime.intents[-1].status == "EXECUTED"
        assert runtime.ownership_view == {}

    def test_unknown_order_id_is_not_guessed(self) -> None:
        runtime, _handed, _bar = self._executing_open()
        assert runtime.order_intent_key("not-registered") is None

    def _executing_close(self) -> tuple[IrLiveRuntime, LiveIntent, Bar]:
        execution = _exec_bars(count=60)
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "2900")
        runtime = _runtime(
            rule=_TestMachineRule.machine_rule(),
            bars={("rb", "15m"): [first, second], ("rb", "1m"): execution},
        )
        open_intent = _open_pending(runtime, first)
        open_bar = next(
            bar for bar in execution if bar.ts == open_intent.execution_open_ts
        )
        runtime.register_bar(open_bar)
        open_handed = runtime.execution_window(open_bar)[0]
        runtime.attach_order(open_handed.intent_key, "open-1", ts=open_bar.ts)
        runtime.apply_order_terminal(
            open_handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=open_bar.ts,
            order_id="open-1",
        )
        runtime.register_bar(second)
        runtime.note_bar_source(second, BAR_SOURCE_TQ)
        runtime.on_signal_bar(second, "s1")
        close_intent = runtime.pending_intents[0]
        close_bar = next(
            bar for bar in execution if bar.ts == close_intent.execution_open_ts
        )
        runtime.register_bar(close_bar)
        return runtime, runtime.execution_window(close_bar)[0], close_bar

    def test_single_leg_reject_does_not_terminate_multi_leg_intent(self) -> None:
        """C2：两腿一腿拒一腿成交，单腿终态不得终结整个 intent。"""
        runtime, close_handed, close_bar = self._executing_close()
        runtime.attach_order(close_handed.intent_key, "close-yday", ts=close_bar.ts)
        runtime.attach_order(close_handed.intent_key, "close-today", ts=close_bar.ts)
        runtime.apply_order_terminal(
            close_handed.intent_key,
            status="REJECTED",
            cumulative=Decimal("0"),
            ts=close_bar.ts,
            order_id="close-yday",
        )
        # 昨仓腿拒单，今仓腿仍在途：intent 不终结，ownership 不变。
        assert runtime.intents[-1].status == "EXECUTING"
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
        runtime.apply_order_terminal(
            close_handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=close_bar.ts + timedelta(minutes=1),
            order_id="close-today",
        )
        # 全部已下发腿终态且累计量满足 → 才终结并释放归属。
        assert runtime.intents[-1].status == "EXECUTED"
        assert runtime.ownership_view == {}

    def test_single_leg_cancel_does_not_terminate_multi_leg_intent(self) -> None:
        """C2：单腿 CANCELLED 也不终结整个 intent，另一腿仍可继续成交。"""
        runtime, close_handed, close_bar = self._executing_close()
        runtime.attach_order(close_handed.intent_key, "close-yday", ts=close_bar.ts)
        runtime.attach_order(close_handed.intent_key, "close-today", ts=close_bar.ts)
        runtime.apply_order_terminal(
            close_handed.intent_key,
            status="CANCELLED",
            cumulative=Decimal("0"),
            ts=close_bar.ts,
            order_id="close-yday",
        )
        assert runtime.intents[-1].status == "EXECUTING"
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
        runtime.apply_order_terminal(
            close_handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=close_bar.ts + timedelta(minutes=1),
            order_id="close-today",
        )
        assert runtime.intents[-1].status == "EXECUTED"
        assert runtime.ownership_view == {}

    def test_status_without_order_id_marks_unknown_without_fill(self) -> None:
        """C2：无 order_id 的 trade.order.status 不得按 intent 虚增成交。"""
        runtime, handed, bar = self._executing_open()
        runtime.apply_order_terminal(
            handed.intent_key,
            status="PARTIAL",
            cumulative=Decimal("1"),
            ts=bar.ts,
            order_id=None,
        )
        assert runtime.intents[0].status == "UNKNOWN"
        assert runtime.ownership_view == {}
        assert runtime.drain_late_fills() == []
        assert any(
            event.event_type == "INTENT_UNKNOWN"
            and event.payload.get("reason") == "ORDER_STATUS_WITHOUT_ORDER_ID"
            for event in runtime.events
        )

    def test_error_without_order_id_marks_unknown_not_terminal(self) -> None:
        """C2-P0：无 order_id 的 ERROR 不终结 intent，保持 UNKNOWN 等成交。"""
        runtime, handed, bar = self._executing_close()
        runtime.attach_order(handed.intent_key, "close-yday", ts=bar.ts)
        runtime.attach_order(handed.intent_key, "close-today", ts=bar.ts)
        runtime.apply_order_terminal(
            handed.intent_key,
            status="REJECTED",
            cumulative=Decimal("0"),
            ts=bar.ts,
            order_id=None,
            reason="CTP 报错且无 OrderRef",
        )
        intent = runtime.intents[-1]
        # 不终结、不释放归属：UNKNOWN 仍是活动态，避免重复平仓。
        assert intent.status == "UNKNOWN"
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
        assert runtime.released_ownership == ()
        # 迟到成交仍按 order_id 回填并最终收敛。
        runtime.apply_order_terminal(
            handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=bar.ts + timedelta(minutes=1),
            order_id="close-today",
        )
        assert runtime.intents[-1].status == "EXECUTED"
        assert runtime.ownership_view == {}

    def test_late_error_after_other_leg_filled_keeps_executed(self) -> None:
        """C2-P0：一腿成交后另一腿 ERROR 迟到，已收敛 intent 不得回退/重放。"""
        runtime, handed, bar = self._executing_close()
        runtime.attach_order(handed.intent_key, "close-yday", ts=bar.ts)
        runtime.attach_order(handed.intent_key, "close-today", ts=bar.ts)
        runtime.apply_order_terminal(
            handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=bar.ts,
            order_id="close-today",
        )
        assert runtime.intents[-1].status == "EXECUTED"
        assert runtime.ownership_view == {}
        released = runtime.released_ownership
        assert len(released) == 1
        runtime.apply_order_terminal(
            handed.intent_key,
            status="REJECTED",
            cumulative=Decimal("0"),
            ts=bar.ts + timedelta(minutes=1),
            order_id="close-yday",
            reason="SHFE 昨仓不足",
        )
        # 已 EXECUTED 的 intent 不回退，ownership 不重复释放。
        assert runtime.intents[-1].status == "EXECUTED"
        assert runtime.ownership_view == {}
        assert runtime.released_ownership == released

    def test_all_legs_rejected_keeps_gateway_error_code(self) -> None:
        """C2-P0：两腿全部 ERROR 才收敛 REJECTED，并保留柜台错误码。"""
        runtime, handed, bar = self._executing_close()
        runtime.attach_order(handed.intent_key, "close-yday", ts=bar.ts)
        runtime.attach_order(handed.intent_key, "close-today", ts=bar.ts)
        runtime.apply_order_terminal(
            handed.intent_key,
            status="REJECTED",
            cumulative=Decimal("0"),
            ts=bar.ts,
            order_id="close-yday",
            reason="SHFE_RISK_LIMIT",
        )
        # 单腿拒单仍保持 EXECUTING，等另一腿。
        assert runtime.intents[-1].status == "EXECUTING"
        runtime.apply_order_terminal(
            handed.intent_key,
            status="REJECTED",
            cumulative=Decimal("0"),
            ts=bar.ts + timedelta(minutes=1),
            order_id="close-today",
            reason="SHFE_RISK_LIMIT",
        )
        intent = runtime.intents[-1]
        assert intent.status == "REJECTED"
        assert intent.error_code == "SHFE_RISK_LIMIT"
        # 拒单不释放持仓归属，避免策略误以为已平仓。
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
        assert runtime.events[-1].event_type == "INTENT_REJECTED"
        assert runtime.events[-1].payload["error_code"] == "SHFE_RISK_LIMIT"

    def test_late_fill_after_terminal_backfills_ownership_once(self) -> None:
        """C2：intent 终态后的迟到成交仍按 order_id 回填，且不重复。"""
        runtime, handed, bar = self._executing_open()
        runtime.attach_order(handed.intent_key, "si-c2-order-1", ts=bar.ts)
        runtime.apply_order_terminal(
            handed.intent_key,
            status="FILLED",
            cumulative=Decimal("1"),
            ts=bar.ts,
            order_id="si-c2-order-1",
        )
        assert runtime.intents[0].status == "EXECUTED"
        # 迟到成交：柜台实际累计 1.5（超过本地已应用 1）。
        runtime.apply_order_fill(
            handed.intent_key,
            order_id="si-c2-order-1",
            cumulative=Decimal("1.5"),
            ts=bar.ts + timedelta(minutes=2),
        )
        assert runtime.intents[0].status == "EXECUTED"
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("1.5")
        late = runtime.drain_late_fills()
        assert len(late) == 1
        assert late[0].order_id == "si-c2-order-1"
        assert late[0].delta == Decimal("0.5")
        # 重复回执：累计水位单调，不重复回填/不重复告警。
        runtime.apply_order_fill(
            handed.intent_key,
            order_id="si-c2-order-1",
            cumulative=Decimal("1.5"),
            ts=bar.ts + timedelta(minutes=3),
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("1.5")
        assert runtime.drain_late_fills() == []

    def test_missing_contract_rejects_instead_of_9999(self) -> None:
        """C2：contract 为空不得回退 9999，直接 fail-closed 告警。"""
        from dataclasses import replace

        signal = replace(_bar("rb", 15, BASE, "3500"), contract="")
        runtime = _runtime(
            bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=40)}
        )
        runtime.register_bar(signal)
        runtime.note_bar_source(signal, BAR_SOURCE_TQ)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.intents == ()
        assert any(
            event.event_type == "INTENT_REJECTED"
            and event.payload.get("error_code") == "CONTRACT_MISSING"
            for event in runtime.events
        )


class _TestMachineRule:
    """两状态 FLAT/LONG，开仓后价格跌破 3000 平仓（与 TestOwnership 同构）。"""

    @staticmethod
    def machine_rule() -> dict[str, Any]:
        machine = {
            "initial": "FLAT",
            "states": {
                "FLAT": {
                    "on": [
                        {
                            "to": "LONG",
                            "when": _condition(cmp="GT", value="3000"),
                            "actions": [
                                {"type": "OPEN", "direction": "LONG", "lots": 1}
                            ],
                        }
                    ]
                },
                "LONG": {
                    "on": [
                        {
                            "to": "FLAT",
                            "when": _condition(cmp="LT", value="3000"),
                            "actions": [{"type": "CLOSE", "scope": "rule"}],
                        }
                    ]
                },
            },
        }
        return _rule(state_machine=machine)


def _repeating_close_rule() -> dict[str, Any]:
    """LONG 状态自转移：每根评估 bar 都尝试 CLOSE（用于验证平仓去重）。"""
    machine = {
        "initial": "FLAT",
        "states": {
            "FLAT": {
                "on": [
                    {
                        "to": "LONG",
                        "when": _condition(cmp="GT", value="3000"),
                        "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                    }
                ]
            },
            "LONG": {
                "on": [
                    {
                        "to": "LONG",
                        "when": _condition(cmp="GT", value="0"),
                        "actions": [{"type": "CLOSE", "scope": "rule"}],
                    },
                    {
                        "to": "FLAT",
                        "when": _condition(cmp="LT", value="-1000000"),
                    },
                ]
            },
        },
    }
    return _rule(state_machine=machine)


class TestCloseDedup:
    """C2 P0：同 (instance,symbol,CLOSE,account) 只允许一个活动平仓 intent。"""

    def _opened_with_close_signal(
        self,
    ) -> tuple[IrLiveRuntime, list[Bar], Any]:
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "2900")
        execution = _exec_bars(count=90)
        runtime = _runtime(
            rule=_repeating_close_rule(),
            bars={("rb", "15m"): [first, second], ("rb", "1m"): execution},
        )
        open_intent = _open_pending(runtime, first)
        open_bar = next(
            bar for bar in execution if bar.ts == open_intent.execution_open_ts
        )
        runtime.register_bar(open_bar)
        handed = runtime.execution_window(open_bar)[0]
        runtime.apply_execution_fill(
            handed.intent_key, quantity=Decimal("1"), ts=open_bar.ts
        )
        runtime.register_bar(second)
        runtime.note_bar_source(second, BAR_SOURCE_TQ)
        runtime.on_signal_bar(second, "s1")
        close_intent = next(
            intent for intent in runtime.pending_intents if intent.action == "CLOSE"
        )
        return runtime, execution, close_intent

    def test_pending_close_blocks_second_close(self) -> None:
        runtime, _execution, close_intent = self._opened_with_close_signal()
        third = _bar("rb", 15, BASE + timedelta(minutes=30), "2800")
        runtime.register_bar(third)
        runtime.note_bar_source(third, BAR_SOURCE_TQ)
        runtime.on_signal_bar(third, "s1")

        closes = [intent for intent in runtime.intents if intent.action == "CLOSE"]
        assert len(closes) == 1
        assert closes[0].intent_key == close_intent.intent_key
        assert closes[0].status == "PENDING"
        blocked = [
            event for event in runtime.events if event.event_type == "CLOSE_IN_FLIGHT"
        ]
        assert blocked
        assert blocked[-1].payload["owner_intent_key"] == close_intent.intent_key
        assert blocked[-1].payload["owner_status"] == "PENDING"

    def test_multileg_executing_and_unknown_close_not_recreated(self) -> None:
        """多腿部分成交保持 EXECUTING；超时 UNKNOWN 后仍不得再建 CLOSE。"""
        runtime, execution, close_intent = self._opened_with_close_signal()
        close_bar = next(
            bar for bar in execution if bar.ts == close_intent.execution_open_ts
        )
        runtime.register_bar(close_bar)
        handed = runtime.execution_window(close_bar)
        assert len(handed) == 1 and handed[0].status == "EXECUTING"
        key = handed[0].intent_key
        # SHFE 平昨 + 平今两腿；一腿部分成交后 intent 仍 EXECUTING。
        runtime.attach_order(key, "leg-yesterday", ts=close_bar.ts)
        runtime.attach_order(key, "leg-today", ts=close_bar.ts)
        runtime.apply_order_fill(
            key,
            order_id="leg-yesterday",
            cumulative=Decimal("0.4"),
            ts=close_bar.ts + timedelta(minutes=1),
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")

        third = _bar("rb", 15, BASE + timedelta(minutes=45), "2800")
        runtime.register_bar(third)
        runtime.note_bar_source(third, BAR_SOURCE_TQ)
        runtime.on_signal_bar(third, "s1")
        closes = [intent for intent in runtime.intents if intent.action == "CLOSE"]
        assert len(closes) == 1 and closes[0].status == "EXECUTING"

        expired = runtime.expire_order_acks(
            close_bar.ts + timedelta(minutes=30), 300
        )
        assert [intent.intent_key for intent in expired] == [key]
        assert expired[0].status == "UNKNOWN"

        fourth = _bar("rb", 15, BASE + timedelta(minutes=60), "2700")
        runtime.register_bar(fourth)
        runtime.note_bar_source(fourth, BAR_SOURCE_TQ)
        runtime.on_signal_bar(fourth, "s1")
        closes = [intent for intent in runtime.intents if intent.action == "CLOSE"]
        assert len(closes) == 1 and closes[0].status == "UNKNOWN"
        blocked = [
            event for event in runtime.events if event.event_type == "CLOSE_IN_FLIGHT"
        ]
        assert len(blocked) >= 2
        assert blocked[-1].payload["owner_status"] == "UNKNOWN"
