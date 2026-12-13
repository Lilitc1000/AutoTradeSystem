"""IR/CODE replay/sandbox 运行时（门禁/intent/ownership/恢复边界）。

只覆盖回放/沙箱范围：不启动生产 ``strategy_core``、不真实下单；IR 复用回测
事件语义，CODE 只产 OrderIntent。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    BAR_REJECT_FINAL_MISSING,
    BAR_REJECT_PARTIAL,
    BAR_REJECT_PROVISIONAL,
    IrLiveRuntime,
    create_live_runtime,
    load_live_spec,
    load_live_spec_from_snapshot,
    replay_ir,
)
from futures_trading.trading.domain.strategy_contract import StrategyContractViolation
from tests.application._strategy_live_runtime_support import (
    _bar,
    _condition,
    _exec_bars,
    _ir,
    _plan,
    _rule,
    _spec,
)
from tests.application._strategy_live_runtime_support import (
    _inject_ir_cost_model as _inject_ir_cost_model,
)

# C5：live 运行时内部统一 naive 北京本地时间（容器 TZ=Asia/Shanghai）；测试
# 按同一口径构造，避免 aware 时间掩盖生产链路的口径不一致。
BASE = datetime(2026, 1, 5, 9, 0)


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

    def test_ir_start_accepts_real_version_risk_schema(self) -> None:
        """C5 回归：版本 params_schema 带系统 risk（JSON Schema properties）仍可启动。

        现场：真实 DB 版本快照的 params_schema 由后端注入 ``risk``（type=object、
        properties/description），旧实现全量交给 IR validator → 422
        ``不支持的字段：properties``。启动只应把 IR 参数交给 validator，risk 保留在
        spec 供风控冻结/展示。
        """
        from futures_trading.trading.application.strategy import RISK_PARAMS_SCHEMA

        spec = _spec(ir=_ir())
        risk_values = {"max_symbol_margin_pct": "0.3", "max_total_margin_pct": "0.9"}
        instance = SimpleNamespace(
            instance_id="si-live-test",
            runtime_kind="IR",
            plan_snapshot=spec.plan,
            plan_hash=spec.plan_hash,
            ir_snapshot=spec.ir,
            compiled_hash=spec.compiled_hash,
            runtime_config=spec.runtime_config,
            account_id=318,
            capital_slice=Decimal("1000000"),
        )
        version = SimpleNamespace(
            kind="IR",
            plan=spec.plan,
            plan_hash=spec.plan_hash,
            ir=spec.ir,
            compiled_hash=spec.compiled_hash,
            params_schema=RISK_PARAMS_SCHEMA,
            params={"risk": risk_values},
        )

        loaded = load_live_spec_from_snapshot(instance=instance, version=version)

        assert loaded.kind == "IR"
        assert loaded.account_id == 318
        # risk 原样保留（schema 与值），但不参与 IR 参数校验。
        assert loaded.params_schema["risk"] == RISK_PARAMS_SCHEMA["risk"]
        assert loaded.params["risk"] == risk_values
        runtime = create_live_runtime(loaded, bars={})
        assert isinstance(runtime, IrLiveRuntime)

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
            '        ctx.open(bar.symbol, "LONG", lots=1)\n'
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
            '        ctx.open(bar.symbol, "LONG", lots=1)\n'
        )
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=code,
            entrypoints={"s1": "S"},
        )
        create_live_runtime(spec, bars={})
        with pytest.raises(StrategyContractViolation) as caught:
            _spec(
                plan=_plan(source="custom_code"),
                kind="CODE",
                source_code=code,
                entrypoints={"s1": "Missing"},
            )
        assert caught.value.code == "CODE_INVALID"


class TestBarGate:
    def test_provisional_partial_and_non_final_bars_are_rejected(self) -> None:
        runtime = create_live_runtime(_spec(ir=_ir()))
        assert runtime.register_bar(_bar("rb", 15, BASE, "3500", provisional=True)) is False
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
            '        ctx.open(bar.symbol, "LONG", lots=1)\n'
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
        runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        result = replay_ir(runtime)
        assert len(result.trades) == 1
        assert result.trades[0]["ts"] == BASE + timedelta(minutes=16)
        assert runtime.ownership_view["rb"].rule_id == "s1"
        assert runtime.pending_intents == ()

    def test_1m_signal_to_1m_execution_uses_immediate_next_bar(self) -> None:
        """C5 P0：IR 与 CODE 同口径，1m→1m 不得跳过 bar.ts+1m。"""
        execution = _exec_bars(count=10)
        rule = _rule(
            timeframes=["1m"],
            evaluate_on=["1m"],
            conditions=_condition(tf="1m"),
        )
        spec = _spec(
            plan=_plan(evaluation=["1m"]),
            ir=_ir(evaluation=["1m"], rules=[rule]),
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): execution})
        result = replay_ir(runtime)
        assert result.trades
        assert result.trades[0]["ts"] == BASE + timedelta(minutes=1)

    def test_15m_signal_to_3m_execution(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [_bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index)) for index in range(10)]
        spec = _spec(plan=_plan(execution="3m"), ir=_ir(execution="3m"))
        runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal], ("rb", "3m"): execution})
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
        execution = [_bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index)) for index in range(10)]
        spec = _spec(plan=_plan(execution="3m"), ir=_ir(execution="3m"))
        runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal], ("rb", "3m"): execution})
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
        created = [event for event in runtime.events if event.event_type == "ACTION_INTENT_CREATED"]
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
        runtime = create_live_runtime(spec, bars={("rb", "15m"): signals, ("rb", "1m"): execution})
        replay_ir(runtime)
        released = [event for event in runtime.events if event.event_type == "OWNERSHIP_RELEASED"]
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
        execution[16] = _bar("rb", 1, BASE + timedelta(minutes=16), "3600", provisional=True)
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        result = replay_ir(runtime)
        assert result.trades == []
        assert result.execution_checks == 0
        assert runtime.intents[0].status == "CANCELLED"
        assert runtime.intents[0].cancel_reason == "EXECUTION_BAR_MISSING"

    def test_partial_and_non_final_bars_do_not_decide_on_direct_drive(self) -> None:
        """外部驱动直接调 on_signal_bar/on_execution_bar 也 fail-closed。"""
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(spec, bars={("rb", "1m"): _exec_bars(count=5)})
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
        rejected = [event for event in restored.events if event.event_type == "INTENT_REJECTED"]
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
        runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        replay_ir(runtime)
        snapshot = runtime.export_snapshot()
        restored = create_live_runtime(spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        restored.restore_snapshot(snapshot)
        late = _bar("rb", 1, BASE - timedelta(hours=1), "3000")
        assert restored.register_bar(late) is False
        assert any(event.event_type == "LATE_BAR_DROPPED" for event in restored.events)
