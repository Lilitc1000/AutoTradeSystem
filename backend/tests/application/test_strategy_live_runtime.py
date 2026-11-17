"""B8-C1：IR/CODE replay/sandbox 运行时（门禁/intent/ownership/恢复边界）。

只覆盖 C1 范围：不启动生产 ``strategy_core``、不真实下单；IR 复用 B8-B
事件语义，CODE 只产 OrderIntent。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.application.strategy_live_runtime import (
    BAR_REJECT_FINAL_MISSING,
    BAR_REJECT_PARTIAL,
    BAR_REJECT_PROVISIONAL,
    CodeLiveRuntime,
    create_live_runtime,
    load_live_spec,
    load_live_spec_from_snapshot,
    replay_ir,
)
from futures_trading.trading.domain.strategy_contract import StrategyContractViolation

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _bar(
    symbol: str,
    minutes: int,
    ts: datetime,
    price: str,
    *,
    volume: str = "100",
    final: bool | None = True,
    provisional: bool = False,
    partial: bool = False,
    contract: str | None = None,
) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal(volume),
        contract=contract or f"{symbol}2510",
        final=final,
        provisional=provisional,
        partial=partial,
    )


def _plan(
    symbols: list[str] | None = None,
    *,
    execution: str = "1m",
    evaluation: list[str] | None = None,
    rule_ids: list[str] | None = None,
    source: str = "form_generated",
) -> dict[str, Any]:
    symbols = symbols or ["rb"]
    evaluation = evaluation or ["15m"]
    rule_ids = rule_ids or ["s1"]
    return {
        "schema_version": 1,
        "source": source,
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": execution, "evaluation": evaluation},
        "rules": [
            {
                "id": rule_id,
                "name": rule_id,
                "summary": f"规则 {rule_id}",
                "execution": {"timeframe": execution, "mode": "next_open"},
            }
            for rule_id in rule_ids
        ],
    }


def _condition(
    *,
    tf: str = "15m",
    field: str = "close",
    cmp: str = "GT",
    value: str = "0",
) -> dict[str, Any]:
    return {
        "op": "CMP",
        "left": {"kind": "BAR_FIELD", "field": field, "tf": tf},
        "cmp": cmp,
        "right": {"kind": "CONST", "value": value},
    }


def _rule(
    rule_id: str = "s1",
    *,
    symbols: list[str] | None = None,
    timeframes: list[str] | None = None,
    evaluate_on: list[str] | None = None,
    conditions: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    state_machine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    timeframes = timeframes or ["15m"]
    rule: dict[str, Any] = {
        "id": rule_id,
        "enabled": True,
        "symbols": symbols,
        "timeframes": timeframes,
        "evaluate_on": evaluate_on or timeframes,
        "conditions": conditions or _condition(tf=timeframes[0]),
        "actions": (
            actions
            if actions is not None
            else [{"type": "OPEN", "direction": "LONG", "lots": 1}]
        ),
        "execution": {"mode": "next_open"},
        "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
        "params": {},
    }
    if state_machine is not None:
        rule["state_machine"] = state_machine
    return rule


def _ir(
    *,
    symbols: list[str] | None = None,
    execution: str = "1m",
    evaluation: list[str] | None = None,
    rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    symbols = symbols or ["rb"]
    evaluation = evaluation or ["15m"]
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": execution, "evaluation": evaluation},
        "rules": rules or [_rule()],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


def _spec(
    *,
    plan: dict[str, Any] | None = None,
    ir: dict[str, Any] | None = None,
    source_code: str | None = None,
    entrypoints: dict[str, str] | None = None,
    kind: str = "IR",
    expected_compiled_hash: str | None = None,
) -> Any:
    return load_live_spec(
        instance_id="si-live-test",
        kind=kind,
        plan=plan or _plan(),
        ir=ir,
        source_code=source_code,
        code_entrypoints=entrypoints,
        expected_compiled_hash=expected_compiled_hash,
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
    )


def _exec_bars(symbol: str = "rb", minutes: int = 1, count: int = 30) -> list[Bar]:
    return [
        _bar(symbol, minutes, BASE + timedelta(minutes=minutes * index), str(3500 + index))
        for index in range(count)
    ]


class TestLoadingGate:
    def test_legacy_kind_is_rejected(self) -> None:
        with pytest.raises(StrategyContractViolation, match="历史策略版本只读") as caught:
            load_live_spec(instance_id="si-x", kind="LEGACY", plan=_plan())
        assert caught.value.code == "LEGACY_STRATEGY_RETIRED"

    def test_missing_kind_is_treated_as_legacy(self) -> None:
        with pytest.raises(StrategyContractViolation) as caught:
            load_live_spec(instance_id="si-x", kind=None, plan=_plan())
        assert caught.value.code == "LEGACY_STRATEGY_RETIRED"

    def test_unknown_kind_is_rejected(self) -> None:
        with pytest.raises(StrategyContractViolation) as caught:
            load_live_spec(instance_id="si-x", kind="IR2", plan=_plan())
        assert caught.value.code == "LIVE_RUNTIME_KIND_INVALID"

    def test_ir_snapshot_hash_mismatch_is_rejected(self) -> None:
        with pytest.raises(StrategyContractViolation) as caught:
            _spec(ir=_ir(), expected_compiled_hash="0" * 64)
        assert caught.value.code == "IR_SNAPSHOT_MISMATCH"

    def test_loads_from_frozen_instance_snapshot(self) -> None:
        spec = _spec(ir=_ir())
        instance = SimpleNamespace(
            instance_id="si-live-test",
            runtime_kind="IR",
            plan_snapshot=spec.plan,
            plan_hash=spec.plan_hash,
            ir_snapshot=spec.ir,
            compiled_hash=spec.compiled_hash,
            runtime_config=spec.runtime_config,
            account_id=7,
        )
        version = SimpleNamespace(
            kind="IR",
            plan=spec.plan,
            plan_hash=spec.plan_hash,
            ir=spec.ir,
            compiled_hash=spec.compiled_hash,
            params_schema={},
            params={},
        )
        loaded = load_live_spec_from_snapshot(instance=instance, version=version)
        assert loaded.kind == "IR"
        assert loaded.account_id == 7
        assert loaded.compiled_hash == spec.compiled_hash

    def test_snapshot_loader_rejects_legacy_instance(self) -> None:
        instance = SimpleNamespace(instance_id="si-x", runtime_kind="LEGACY")
        version = SimpleNamespace(kind="LEGACY")
        with pytest.raises(StrategyContractViolation) as caught:
            load_live_spec_from_snapshot(instance=instance, version=version)
        assert caught.value.code == "LEGACY_STRATEGY_RETIRED"

    def test_snapshot_loader_rejects_kind_mismatch(self) -> None:
        spec = _spec(ir=_ir())
        instance = SimpleNamespace(
            instance_id="si-live-test",
            runtime_kind="IR",
            plan_snapshot=spec.plan,
            plan_hash=spec.plan_hash,
            ir_snapshot=spec.ir,
            compiled_hash=spec.compiled_hash,
            runtime_config=spec.runtime_config,
            account_id=None,
        )
        version = SimpleNamespace(kind="CODE")
        with pytest.raises(StrategyContractViolation) as caught:
            load_live_spec_from_snapshot(instance=instance, version=version)
        assert caught.value.code == "IR_SNAPSHOT_MISMATCH"

    def test_code_entrypoints_must_match_plan_rules(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.buy(bar.symbol)\n"
        )
        with pytest.raises(StrategyContractViolation) as caught:
            _spec(
                plan=_plan(source="custom_code"),
                kind="CODE",
                source_code=code,
                entrypoints={"other": "S"},
            )
        assert caught.value.code == "PLAN_RULE_MISMATCH"

    def test_code_entrypoint_class_must_exist(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.buy(bar.symbol)\n"
        )
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=code,
            entrypoints={"s1": "S"},
        )
        create_live_runtime(spec, bars={})
        bad = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=code,
            entrypoints={"s1": "Missing"},
        )
        with pytest.raises(StrategyContractViolation) as caught:
            create_live_runtime(bad, bars={})
        assert caught.value.code == "CODE_INVALID"


class TestBarGate:
    def test_provisional_partial_and_non_final_bars_are_rejected(self) -> None:
        runtime = create_live_runtime(_spec(ir=_ir()))
        assert runtime.register_bar(
            _bar("rb", 15, BASE, "3500", provisional=True)
        ) is False
        assert runtime.register_bar(_bar("rb", 15, BASE, "3500", partial=True)) is False
        assert runtime.register_bar(_bar("rb", 15, BASE, "3500", final=False)) is False
        assert runtime.register_bar(_bar("rb", 15, BASE, "3500", final=None)) is False
        assert runtime.register_bar(_bar("rb", 15, BASE, "3500")) is True
        assert runtime.rejected_bar_counts == {
            BAR_REJECT_PROVISIONAL: 1,
            BAR_REJECT_PARTIAL: 1,
            BAR_REJECT_FINAL_MISSING: 2,
        }

    def test_code_runtime_uses_same_bar_gate(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.buy(bar.symbol)\n"
        )
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=code,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(spec, bars={})
        assert runtime.register_bar(_bar("rb", 15, BASE, "3500", partial=True)) is False
        assert runtime.rejected_bar_counts[BAR_REJECT_PARTIAL] == 1


class TestIrReplay:
    def test_single_period_single_symbol_replay(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(
            spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        result = replay_ir(runtime)
        assert len(result.trades) == 1
        assert result.trades[0]["ts"] == BASE + timedelta(minutes=16)
        assert runtime.ownership_view["rb"].rule_id == "s1"
        assert runtime.pending_intents == ()

    def test_15m_signal_to_3m_execution(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [
            _bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index))
            for index in range(10)
        ]
        spec = _spec(plan=_plan(execution="3m"), ir=_ir(execution="3m"))
        runtime = create_live_runtime(
            spec, bars={("rb", "15m"): [signal], ("rb", "3m"): execution}
        )
        replay_ir(runtime)
        assert runtime.trades[0]["ts"] == BASE + timedelta(minutes=18)

    def test_multi_symbol_isolation(self) -> None:
        signals = [_bar(symbol, 15, BASE, "3500") for symbol in ("rb", "cu")]
        bars = {("rb", "15m"): [signals[0]], ("cu", "15m"): [signals[1]]}
        bars[("rb", "1m")] = _exec_bars("rb", count=20)
        bars[("cu", "1m")] = _exec_bars("cu", count=20)
        spec = _spec(
            plan=_plan(["rb", "cu"]),
            ir=_ir(symbols=["rb", "cu"], rules=[_rule(symbols=["rb", "cu"])]),
        )
        runtime = create_live_runtime(spec, bars=bars)
        result = replay_ir(runtime)
        assert {trade["symbol"] for trade in result.trades} == {"rb", "cu"}
        assert set(runtime.ownership_view) == {"rb", "cu"}

    def test_lookahead_checks_pass(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [
            _bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index))
            for index in range(10)
        ]
        spec = _spec(plan=_plan(execution="3m"), ir=_ir(execution="3m"))
        runtime = create_live_runtime(
            spec, bars={("rb", "15m"): [signal], ("rb", "3m"): execution}
        )
        result = replay_ir(runtime)
        assert result.lookahead_checks > 0
        assert result.lookahead_violations == []

    def test_intent_single_bar_window_cancels_without_execution_bar(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal]})
        replay_ir(runtime)
        intents = runtime.intents
        assert len(intents) == 1
        assert intents[0].action == "OPEN"
        assert intents[0].status == "CANCELLED"
        assert intents[0].cancel_reason == "EXECUTION_BAR_MISSING"

    def test_duplicate_signal_bar_does_not_duplicate_intent(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal]})
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        runtime.on_signal_bar(signal, "s1")
        created = [
            event
            for event in runtime.events
            if event.event_type == "ACTION_INTENT_CREATED"
        ]
        assert len(created) == 1
        assert len(runtime.intents) == 1

    def test_flat_state_releases_ownership(self) -> None:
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
                            "to": "FLAT",
                            "when": _condition(cmp="LT", value="3000"),
                            "actions": [{"type": "CLOSE", "scope": "rule"}],
                        }
                    ]
                },
            },
        }
        rule = _rule(actions=[], state_machine=machine)
        signals = [
            _bar("rb", 15, BASE, "3600"),
            _bar("rb", 15, BASE + timedelta(minutes=15), "2900"),
        ]
        execution = _exec_bars(count=50)
        spec = _spec(ir=_ir(rules=[rule]))
        runtime = create_live_runtime(
            spec, bars={("rb", "15m"): signals, ("rb", "1m"): execution}
        )
        replay_ir(runtime)
        released = [
            event
            for event in runtime.events
            if event.event_type == "OWNERSHIP_RELEASED"
        ]
        assert released
        assert released[-1].payload["release_reason"] == "FLAT"
        assert runtime.ownership_view == {}

    def test_provisional_signal_bar_is_not_decided(self) -> None:
        """provisional 15m（final=True 但 tick 暂定）不得推进决策/产生 intent。"""
        provisional = _bar("rb", 15, BASE, "3500", provisional=True)
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(
            spec,
            bars={("rb", "15m"): [provisional], ("rb", "1m"): _exec_bars(count=20)},
        )
        result = replay_ir(runtime)
        assert runtime.intents == ()
        assert result.trades == []
        assert result.execution_checks == 0
        assert runtime.rejected_bar_counts[BAR_REJECT_PROVISIONAL] >= 1

    def test_final_signal_bar_decides_after_provisional_same_ts(self) -> None:
        """同一 ts 的 provisional 被拒后，真 final 仍可正常决策。"""
        provisional = _bar("rb", 15, BASE, "3400", provisional=True)
        final = _bar("rb", 15, BASE, "3500")
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(
            spec,
            bars={
                ("rb", "15m"): [provisional, final],
                ("rb", "1m"): _exec_bars(count=20),
            },
        )
        result = replay_ir(runtime)
        assert len(result.trades) == 1
        assert runtime.intents[0].signal_bar_close == Decimal("3500")
        assert result.trades[0]["ts"] == BASE + timedelta(minutes=16)

    def test_provisional_execution_bar_does_not_fill(self) -> None:
        """provisional 执行 bar 不得撮合；intent 按执行窗口缺失取消。"""
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        execution[16] = _bar(
            "rb", 1, BASE + timedelta(minutes=16), "3600", provisional=True
        )
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(
            spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        result = replay_ir(runtime)
        assert result.trades == []
        assert result.execution_checks == 0
        assert runtime.intents[0].status == "CANCELLED"
        assert runtime.intents[0].cancel_reason == "EXECUTION_BAR_MISSING"

    def test_partial_and_non_final_bars_do_not_decide_on_direct_drive(self) -> None:
        """外部驱动直接调 on_signal_bar/on_execution_bar 也 fail-closed。"""
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(
            spec, bars={("rb", "1m"): _exec_bars(count=5)}
        )
        partial = _bar("rb", 15, BASE, "3500", partial=True)
        runtime.on_signal_bar(partial, "s1")
        non_final = _bar("rb", 15, BASE, "3500", final=None)
        runtime.on_signal_bar(non_final, "s1")
        assert runtime.intents == ()
        assert runtime.rejected_bar_counts[BAR_REJECT_PARTIAL] == 1
        assert runtime.rejected_bar_counts[BAR_REJECT_FINAL_MISSING] == 1
        partial_exec = _bar("rb", 1, BASE, "3500", partial=True)
        runtime.on_execution_bar(partial_exec)
        assert runtime.rejected_bar_counts[BAR_REJECT_PARTIAL] == 2
        assert runtime.trades == []


class TestRecoveryBoundary:
    def test_snapshot_restores_state_and_ownership_but_not_pending(self) -> None:
        execution_rb = _exec_bars(count=60)
        execution_cu = _exec_bars("cu", count=60)
        first_signal = _bar("rb", 15, BASE - timedelta(minutes=15), "3200")
        cu_signal = _bar("cu", 15, BASE, "70000")
        bars = {
            ("rb", "15m"): [first_signal],
            ("rb", "1m"): execution_rb,
            ("cu", "15m"): [cu_signal],
            ("cu", "1m"): execution_cu,
        }
        spec = _spec(
            plan=_plan(["rb", "cu"]),
            ir=_ir(symbols=["rb", "cu"], rules=[_rule(symbols=["rb", "cu"])]),
        )
        runtime = create_live_runtime(spec, bars=bars)
        # rb 开仓成交 → ownership；cu 留下 PENDING（执行 bar 尚未推进）。
        runtime.register_bar(first_signal)
        runtime.on_signal_bar(first_signal, "s1")
        open_intent = runtime.pending_intents[0]
        runtime.advance_to(open_intent.execution_open_ts + timedelta(minutes=1))
        runtime.register_bar(execution_rb[1])
        runtime.on_execution_bar(execution_rb[1])
        runtime.register_bar(cu_signal)
        runtime.on_signal_bar(cu_signal, "s1")
        assert runtime.pending_intents
        assert runtime.ownership_view["rb"].rule_id == "s1"
        snapshot = runtime.export_snapshot()

        restored = create_live_runtime(spec, bars=bars)
        restored.restore_snapshot(snapshot)
        assert restored.pending_intents == ()
        assert restored.ownership_view["rb"].rule_id == "s1"
        # 恢复模式禁止开仓（cu 尚无归属）。
        next_cu = _bar("cu", 15, BASE + timedelta(minutes=15), "70100")
        restored.register_bar(next_cu)
        restored.on_signal_bar(next_cu, "s1")
        rejected = [
            event for event in restored.events if event.event_type == "INTENT_REJECTED"
        ]
        assert rejected
        assert rejected[-1].payload["error_code"] == "RECOVERY_OPEN_BLOCKED"
        restored.complete_recovery()
        later_cu = _bar("cu", 15, BASE + timedelta(minutes=30), "70200")
        restored.register_bar(later_cu)
        restored.on_signal_bar(later_cu, "s1")
        assert restored.pending_intents

    def test_late_bar_after_restore_is_dropped(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=10)
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(
            spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        replay_ir(runtime)
        snapshot = runtime.export_snapshot()
        restored = create_live_runtime(
            spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        restored.restore_snapshot(snapshot)
        late = _bar("rb", 1, BASE - timedelta(hours=1), "3000")
        assert restored.register_bar(late) is False
        assert any(event.event_type == "LATE_BAR_DROPPED" for event in restored.events)


class TestCodeReplay:
    CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        if ctx.position(bar.symbol) is None:\n"
        "            ctx.buy(bar.symbol)\n"
        "        else:\n"
        "            ctx.close(bar.symbol)\n"
    )

    def _runtime(self, *, bars: dict[tuple[str, str], list[Bar]]) -> CodeLiveRuntime:
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=self.CODE,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(spec, bars=bars)
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    def test_code_signal_creates_intent_and_dedups(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=30)
        runtime = self._runtime(
            bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        runtime.on_signal_bar(signal, "s1")
        assert len(runtime.intents) == 1
        intent = runtime.intents[0]
        assert intent.action == "OPEN"
        assert intent.status == "PENDING"
        assert intent.signal_bar_close == Decimal("3500")

    def test_missing_contract_rejects_instead_of_9999(self) -> None:
        """C2：CODE live 空 contract 不回退 9999，直接 fail-closed 告警。"""
        from dataclasses import replace

        signal = replace(_bar("rb", 15, BASE, "3500"), contract="")
        runtime = self._runtime(
            bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=30)}
        )
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.intents == ()
        assert any(
            event.event_type == "INTENT_REJECTED"
            and event.payload.get("error_code") == "CONTRACT_MISSING"
            for event in runtime.events
        )

    def test_code_intent_window_expires_without_executor(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=30)
        runtime = self._runtime(
            bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intent = runtime.pending_intents[0]
        executable = runtime.on_execution_bar(execution[16])
        assert [item.intent_key for item in executable] == [intent.intent_key]
        runtime.advance_to(execution[17].ts + timedelta(minutes=1))
        assert runtime.intents[0].status == "CANCELLED"
        assert runtime.intents[0].cancel_reason == "EXECUTION_WINDOW_MISSED"

    def test_code_sandbox_fill_acquires_and_releases_ownership(self) -> None:
        first_signal = _bar("rb", 15, BASE, "3500")
        second_signal = _bar("rb", 15, BASE + timedelta(minutes=15), "3600")
        execution = _exec_bars(count=60)
        runtime = self._runtime(
            bars={("rb", "15m"): [first_signal, second_signal], ("rb", "1m"): execution}
        )
        runtime.register_bar(first_signal)
        runtime.on_signal_bar(first_signal, "s1")
        open_intent = runtime.pending_intents[0]
        runtime.apply_fill(open_intent.intent_key, ts=execution[16].ts)
        assert runtime.ownership_view["rb"].rule_id == "s1"

        runtime.register_bar(second_signal)
        runtime.on_signal_bar(second_signal, "s1")
        close_intent = runtime.pending_intents[0]
        assert close_intent.action == "CLOSE"
        runtime.apply_fill(close_intent.intent_key, ts=execution[31].ts)
        assert runtime.ownership_view == {}

    def test_code_replay_is_deterministic(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=30)
        runtime = self._runtime(
            bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
        )
        result = runtime.replay()
        assert result.runtime_kind == "CODE"
        assert result.bars_processed > 0
        assert len(result.intents) == 1
        assert result.intents[0].status == "CANCELLED"

    MULTI_RULE_CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S1(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        ctx.buy(bar.symbol)\n"
        "\n"
        "class S2(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        ctx.buy(bar.symbol)\n"
    )

    def _multi_rule_runtime(
        self, *, bars: dict[tuple[str, str], list[Bar]]
    ) -> CodeLiveRuntime:
        spec = _spec(
            plan=_plan(rule_ids=["s1", "s2"], source="custom_code"),
            kind="CODE",
            source_code=self.MULTI_RULE_CODE,
            entrypoints={"s1": "S1", "s2": "S2"},
        )
        runtime = create_live_runtime(spec, bars=bars)
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    def test_two_rules_same_symbol_keep_only_one_active_open(self) -> None:
        """跨 rule 同 symbol：第二个 rule 的 OPEN 被 blocked，不产生第二笔 intent。"""
        signal = _bar("rb", 15, BASE, "3500")
        runtime = self._multi_rule_runtime(
            bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=30)}
        )
        result = runtime.replay()
        opens = [intent for intent in result.intents if intent.action == "OPEN"]
        assert len(opens) == 1
        assert opens[0].rule_id == "s1"
        assert {intent.rule_id for intent in result.intents} == {"s1"}
        blocked = [
            event
            for event in result.events
            if event.event_type == "POSITION_HELD_BLOCKED"
        ]
        assert len(blocked) == 1
        assert blocked[0].rule_id == "s2"
        assert blocked[0].payload["owner_rule"] == "s1"
        assert blocked[0].payload["owner_intent_key"] == opens[0].intent_key

    def test_second_close_signal_is_blocked_while_close_in_flight(self) -> None:
        """CODE：CLOSE 处于 PENDING/EXECUTING/UNKNOWN 时不得再建 CLOSE。"""
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "3600")
        third = _bar("rb", 15, BASE + timedelta(minutes=30), "3700")
        execution = _exec_bars(count=90)
        runtime = self._runtime(
            bars={
                ("rb", "15m"): [first, second, third],
                ("rb", "1m"): execution,
            }
        )
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        open_intent = runtime.pending_intents[0]
        runtime.apply_fill(open_intent.intent_key, ts=execution[16].ts)

        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        close_intent = runtime.pending_intents[0]
        assert close_intent.action == "CLOSE"

        runtime.register_bar(third)
        runtime.on_signal_bar(third, "s1")
        closes = [
            intent for intent in runtime.intents if intent.action == "CLOSE"
        ]
        assert len(closes) == 1
        assert closes[0].intent_key == close_intent.intent_key
        blocked = [
            event
            for event in runtime.events
            if event.event_type == "CLOSE_IN_FLIGHT"
        ]
        assert blocked
        assert blocked[-1].payload["owner_intent_key"] == close_intent.intent_key
