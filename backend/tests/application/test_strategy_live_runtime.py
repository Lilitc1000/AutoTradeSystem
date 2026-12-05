"""B8-C1：IR/CODE replay/sandbox 运行时（门禁/intent/ownership/恢复边界）。

只覆盖 C1 范围：不启动生产 ``strategy_core``、不真实下单；IR 复用 B8-B
事件语义，CODE 只产 OrderIntent。
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.common.trading_calendar import trading_day_of
from futures_trading.processes.live_sandbox_worker import LiveCodeWorker
from futures_trading.sandbox import SandboxError, SandboxUnavailable
from futures_trading.sandbox_protocol import bar_to_payload
from futures_trading.strategy_sdk import SdkPrivateAccessError
from futures_trading.trading.application import strategy_live_runtime
from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy_ir_runtime import _IndicatorSeries
from futures_trading.trading.application.strategy_live_runtime import (
    BAR_REJECT_FINAL_MISSING,
    BAR_REJECT_PARTIAL,
    BAR_REJECT_PROVISIONAL,
    CodeLiveRuntime,
    IrLiveRuntime,
    LiveRollAdjuster,
    create_live_runtime,
    load_live_spec,
    load_live_spec_from_snapshot,
    replay_ir,
)
from futures_trading.trading.domain.strategy_contract import StrategyContractViolation
from futures_trading.trading.domain.strategy_ir.indicators import compute_indicator
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyVersion,
    Trade,
    TradeAccount,
    WebUser,
)
from futures_trading.trading.router import protective_orders as protective_router
from tests.support.cost import legacy_cost_model

# C5：live 运行时内部统一 naive 北京本地时间（容器 TZ=Asia/Shanghai）；测试
# 按同一口径构造，避免 aware 时间掩盖生产链路的口径不一致。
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


@pytest.fixture(autouse=True)
def _inject_ir_cost_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """A2：IR 运行时统一注入零成本测试夹具。

    生产 ``create_live_runtime`` 保持 fail-closed（未注入 CostModel 即拒绝成交），
    测试在构造后补测试口径模型（滑点/手续费 0、保证金 12%），避免逐用例补丁。
    """
    original_init = IrLiveRuntime.__init__

    def _init(self: IrLiveRuntime, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        self._cost_model = legacy_cost_model(
            symbols=tuple(self._symbols),
            commission_per_lot=Decimal("0"),
            ticks=Decimal("0"),
        )

    monkeypatch.setattr(IrLiveRuntime, "__init__", _init)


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
        from futures_trading.trading.application.strategy_service import RISK_PARAMS_SCHEMA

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
            "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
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
            "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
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
            "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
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
        "            ctx.open(bar.symbol, \"LONG\", lots=1)\n"
        "        else:\n"
        "            ctx.close(bar.symbol)\n"
    )

    def _runtime(
        self,
        *,
        bars: dict[tuple[str, str], list[Bar]],
        plan: dict[str, Any] | None = None,
        source_code: str | None = None,
        entrypoints: dict[str, str] | None = None,
    ) -> CodeLiveRuntime:
        spec = _spec(
            plan=plan or _plan(source="custom_code"),
            kind="CODE",
            source_code=source_code or self.CODE,
            entrypoints=entrypoints or {"s1": "S"},
        )
        runtime = create_live_runtime(spec, bars=bars)
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    def test_1m_to_1m_replay_uses_immediate_next_bar(self) -> None:
        """C5 P0：1m→1m 的 next_open 必须是 bar.ts+1m，不得跳一根。"""
        runtime = self._runtime(
            bars={("rb", "1m"): _exec_bars(count=5)},
            plan=_plan(source="custom_code", evaluation=["1m"]),
        )
        result = runtime.replay()
        opens = [intent for intent in result.intents if intent.action == "OPEN"]
        assert opens
        # 第一笔信号 bar 9:00 的执行窗口必须是 9:01，而不是跳一根的 9:02。
        assert opens[0].execution_open_ts == BASE + timedelta(minutes=1)
        # replay 的 9:01 执行事件必须命中该窗口（handed 后才会是 MISSED，
        # 若窗口被算成 9:02 则 9:01 不会 hand）。
        assert opens[0].cancel_reason == "EXECUTION_WINDOW_MISSED"
        # 旧 PENDING 存活期间的新信号只能阻断，不得 SUPERSEDE。
        assert not any(
            event.event_type == "INTENT_SUPERSEDED" for event in result.events
        )
        blocked = [
            event
            for event in result.events
            if event.event_type == "POSITION_HELD_BLOCKED"
        ]
        assert blocked
        assert blocked[0].payload["owner_status"] == "PENDING"

    def test_same_rule_pending_open_is_not_superseded_by_new_signal(self) -> None:
        """C5 P0：同 rule 已有 PENDING OPEN 时新信号只阻断，不 SUPERSEDE。"""
        runtime = self._runtime(
            bars={("rb", "1m"): _exec_bars(count=5)},
            plan=_plan(source="custom_code", evaluation=["1m"]),
        )
        first = _bar("rb", 1, BASE, "3500")
        second = _bar("rb", 1, BASE + timedelta(minutes=1), "3501")
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        pending = runtime.pending_intents[0]
        assert pending.execution_open_ts == BASE + timedelta(minutes=1)

        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        assert len([item for item in runtime.intents if item.action == "OPEN"]) == 1
        assert runtime.intents[0].status == "PENDING"
        assert runtime.intents[0].intent_key == pending.intent_key
        assert runtime.intents[0].execution_open_ts == BASE + timedelta(minutes=1)
        assert not any(
            event.event_type == "INTENT_SUPERSEDED" for event in runtime.events
        )
        blocked = [
            event
            for event in runtime.events
            if event.event_type == "POSITION_HELD_BLOCKED"
        ]
        assert blocked
        assert blocked[-1].payload["owner_status"] == "PENDING"
        assert blocked[-1].payload["owner_intent_key"] == pending.intent_key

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

    def test_code_roll_over_close_keeps_owned_contract(self) -> None:
        """R-23.4：CODE 换月后的 CLOSE 同样按 ownership 合约报单。"""
        roll = RollEvent(
            symbol="rb",
            ts=BASE + timedelta(minutes=2),
            old_contract="rb2510",
            new_contract="rb2601",
            old_price=Decimal("3600"),
            new_price=Decimal("2900"),
            source="l7_l8",
            verified=True,
        )
        bars = [
            _bar("rb", 1, BASE, "3600", contract=roll.old_contract),
            _bar("rb", 1, BASE + timedelta(minutes=1), "3600", contract=roll.old_contract),
            _bar("rb", 1, BASE + timedelta(minutes=2), "2900", contract=roll.new_contract),
            _bar("rb", 1, BASE + timedelta(minutes=3), "2900", contract=roll.new_contract),
        ]
        runtime = self._runtime(
            bars={("rb", "1m"): bars},
            plan=_plan(source="custom_code", evaluation=["1m"]),
        )
        runtime.register_bar(bars[0])
        runtime.on_signal_bar(bars[0], "s1")
        open_intent = runtime.pending_intents[0]
        assert open_intent.contract == roll.old_contract
        runtime.apply_fill(open_intent.intent_key, ts=bars[1].ts)
        assert runtime.ownership_view["rb"].contract == roll.old_contract

        runtime.register_bar(bars[2])
        runtime.on_signal_bar(bars[2], "s1")
        close_intent = runtime.pending_intents[0]
        assert close_intent.action == "CLOSE"
        assert close_intent.contract == roll.old_contract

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
        "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
        "\n"
        "class S2(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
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


CODE_OPEN_SOURCE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        if ctx.position(bar.symbol) is None:\n"
    "            ctx.open(bar.symbol, \"LONG\", lots=1)\n"
)


def _ir_owned_runtime() -> IrLiveRuntime:
    """IR runtime：开 1 手建立 ownership（不依赖回放撮合）。"""
    signal = _bar("rb", 15, BASE, "3500")
    spec = _spec(
        ir=_ir(rules=[_rule(actions=[{"type": "OPEN", "direction": "LONG", "lots": 1}])])
    )
    runtime = create_live_runtime(
        spec,
        bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=30)},
    )
    assert isinstance(runtime, IrLiveRuntime)
    runtime.register_bar(signal)
    runtime.on_signal_bar(signal, "s1")
    intent = runtime.pending_intents[0]
    runtime.attach_order(intent.intent_key, "order-open-1", ts=BASE + timedelta(minutes=1))
    runtime.apply_order_fill(
        intent.intent_key,
        order_id="order-open-1",
        cumulative=Decimal("1"),
        ts=BASE + timedelta(minutes=1),
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
    return runtime


def _code_owned_runtime() -> CodeLiveRuntime:
    """CODE runtime：开 1 手建立 ownership（同 IR 口径）。"""
    runtime = _code_runtime_for_external_close()
    signal = _bar("rb", 15, BASE, "3500")
    runtime.register_bar(signal)
    runtime.on_signal_bar(signal, "s1")
    intent = runtime.pending_intents[0]
    runtime.attach_order(intent.intent_key, "order-open-1", ts=BASE + timedelta(minutes=1))
    runtime.apply_order_fill(
        intent.intent_key,
        order_id="order-open-1",
        cumulative=Decimal("1"),
        ts=BASE + timedelta(minutes=1),
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
    return runtime


def _code_runtime_for_external_close() -> CodeLiveRuntime:
    spec = _spec(
        plan=_plan(source="custom_code"),
        kind="CODE",
        source_code=CODE_OPEN_SOURCE,
        entrypoints={"s1": "S"},
    )
    runtime = create_live_runtime(spec, bars={("rb", "1m"): _exec_bars(count=30)})
    assert isinstance(runtime, CodeLiveRuntime)
    return runtime


def _owned_runtime(kind: str) -> IrLiveRuntime | CodeLiveRuntime:
    return _ir_owned_runtime() if kind == "ir" else _code_owned_runtime()


class TestExternalCloseFill:
    """R-23.4：未登记 order_id 的手动/外部平仓成交按 symbol 扣减归属。"""

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_full_close_releases_ownership_and_emits_flat(self, kind: str) -> None:
        runtime = _owned_runtime(kind)
        events_before = len(runtime.events)
        changed = runtime.apply_external_close_fill(
            "rb", Decimal("1"), ts=BASE + timedelta(minutes=5), order_id="manual-1"
        )
        assert changed is True
        assert runtime.ownership_view == {}
        assert len(runtime.released_ownership) == 1
        released = [
            event
            for event in runtime.events[events_before:]
            if event.event_type == "OWNERSHIP_RELEASED"
        ]
        assert len(released) == 1
        assert released[0].payload["release_reason"] == "FLAT"
        assert released[0].payload["external"] is True
        assert released[0].payload["order_id"] == "manual-1"
        assert released[0].rule_id == "s1"

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_partial_close_keeps_ownership_and_emits_reduced(self, kind: str) -> None:
        runtime = _owned_runtime(kind)
        events_before = len(runtime.events)
        changed = runtime.apply_external_close_fill(
            "rb", Decimal("0.6"), ts=BASE + timedelta(minutes=5), order_id="manual-2"
        )
        assert changed is True
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.4")
        assert runtime.released_ownership == ()
        events = runtime.events[events_before:]
        assert not any(event.event_type == "OWNERSHIP_RELEASED" for event in events)
        reduced = [event for event in events if event.event_type == "OWNERSHIP_REDUCED"]
        assert len(reduced) == 1
        assert reduced[0].payload["remaining_before"] == "1"
        assert reduced[0].payload["remaining_after"] == "0.4"
        assert reduced[0].payload["quantity"] == "0.6"
        assert reduced[0].payload["external"] is True

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_cumulative_fill_only_applies_delta(self, kind: str) -> None:
        """filled_quantity 是订单累计量：0.4→1 只扣 0.6，不重复扣 0.4。"""
        runtime = _owned_runtime(kind)
        ts = BASE + timedelta(minutes=5)
        assert runtime.apply_external_close_fill(
            "rb",
            Decimal("0.4"),
            ts=ts,
            order_id="manual-cum",
            filled_quantity=Decimal("0.4"),
            trade_id="trade-1",
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")
        events_before = len(runtime.events)
        assert runtime.apply_external_close_fill(
            "rb",
            Decimal("0.6"),
            ts=ts + timedelta(seconds=1),
            order_id="manual-cum",
            filled_quantity=Decimal("1"),
            trade_id="trade-2",
        )
        assert runtime.ownership_view == {}
        released = [
            event
            for event in runtime.events[events_before:]
            if event.event_type == "OWNERSHIP_RELEASED"
        ]
        assert len(released) == 1
        assert released[0].payload["quantity"] == "0.6"
        assert released[0].payload["remaining_before"] == "0.6"

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_duplicate_fill_is_not_applied_twice(self, kind: str) -> None:
        """同一 trade.fill（同 order_id + 同累计量）重复投递不重复扣。"""
        runtime = _owned_runtime(kind)
        ts = BASE + timedelta(minutes=5)
        assert runtime.apply_external_close_fill(
            "rb",
            Decimal("0.4"),
            ts=ts,
            order_id="manual-dup",
            filled_quantity=Decimal("0.4"),
            trade_id="trade-dup",
        )
        events_before = len(runtime.events)
        assert not runtime.apply_external_close_fill(
            "rb",
            Decimal("0.4"),
            ts=ts + timedelta(seconds=1),
            order_id="manual-dup",
            filled_quantity=Decimal("0.4"),
            trade_id="trade-dup",
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")
        assert len(runtime.events) == events_before

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_duplicate_trade_id_without_cumulative_is_ignored(self, kind: str) -> None:
        """无累计量时按 trade_id 去重，同笔成交不重复扣。"""
        runtime = _owned_runtime(kind)
        ts = BASE + timedelta(minutes=5)
        assert runtime.apply_external_close_fill(
            "rb", Decimal("0.4"), ts=ts, order_id="manual-tid", trade_id="trade-tid"
        )
        assert not runtime.apply_external_close_fill(
            "rb",
            Decimal("0.4"),
            ts=ts + timedelta(seconds=1),
            order_id="manual-tid",
            trade_id="trade-tid",
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_close_without_ownership_is_ignored(self, kind: str) -> None:
        runtime = _owned_runtime(kind)
        assert runtime.apply_external_close_fill(
            "rb", Decimal("1"), ts=BASE + timedelta(minutes=5), order_id="manual-3"
        )
        # 归属已清空；再来一笔外部平仓不得制造负仓/重复事件。
        events_before = len(runtime.events)
        changed = runtime.apply_external_close_fill(
            "rb", Decimal("1"), ts=BASE + timedelta(minutes=6), order_id="manual-4"
        )
        assert changed is False
        assert not any(
            event.event_type == "OWNERSHIP_RELEASED"
            for event in runtime.events[events_before:]
        )
        assert runtime.ownership_view == {}


class TestCodeOpenLotsAndProtection:
    """C3 review P0：CODE ``ctx.open`` 的 lots/stop/take 必须全链路透传。"""

    RISK_CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        if ctx.position(bar.symbol) is None:\n"
        "            ctx.open(bar.symbol, \"LONG\", stop_loss=3400, take_profit=3600, reason=\"risk\")\n"
    )

    def _runtime(self, code: str) -> CodeLiveRuntime:
        signal = _bar("rb", 15, BASE, "3500")
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=code,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(
            spec,
            bars={
                ("rb", "15m"): [signal],
                ("rb", "1m"): _exec_bars(count=30),
            },
        )
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    def test_risk_lots_and_protection_are_propagated(self) -> None:
        runtime = self._runtime(self.RISK_CODE)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intent = runtime.intents[0]
        # 初始资金 1,000,000 × 1% ÷ (100 点 × 乘数 10) = 10 手。
        assert intent.quantity == Decimal("10")
        assert intent.quantity_mode == "RISK"
        assert intent.requested_lots is None
        assert intent.stop_loss_price == Decimal("3400")
        assert intent.take_profit_price == Decimal("3600")
        created = [
            event
            for event in runtime.events
            if event.event_type == "ACTION_INTENT_CREATED"
        ]
        assert created[0].payload["stop_loss_price"] == "3400"
        assert created[0].payload["take_profit_price"] == "3600"

    def test_fixed_lots_are_not_overridden(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.open(bar.symbol, \"LONG\", lots=3, stop_loss=3400, take_profit=3600)\n"
        )
        runtime = self._runtime(code)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intent = runtime.intents[0]
        assert intent.quantity == Decimal("3")
        assert intent.quantity_mode == "FIXED"
        assert intent.requested_lots == 3
        assert intent.stop_loss_price == Decimal("3400")
        assert intent.take_profit_price == Decimal("3600")

    def test_risk_without_stop_is_rejected_not_defaulted_to_one_lot(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        stop = ctx.params.get(\"stop\")\n"
            "        ctx.open(bar.symbol, \"LONG\", stop_loss=stop)\n"
        )
        runtime = self._runtime(code)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.intents == ()
        rejected = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("error_code") == "LOTS_RISK_UNSUPPORTED"
        ]
        assert rejected

    def test_default_template_still_creates_and_runs(self) -> None:
        """默认模板（SMA 金叉 + ATR 止损）在 SDK v2 下仍可创建/运行。"""
        from futures_trading.trading.application.default_strategies import (
            TREND_ATR_CODE,
        )

        # 前 60 根缓慢下跌给 ATR 预热，后 20 根拉升制造均线金叉。
        closes = [Decimal("3600") - Decimal("1") * index for index in range(60)]
        closes += [closes[-1] + Decimal("30") * (index + 1) for index in range(20)]
        bars = [
            _bar(
                "rb",
                15,
                BASE + timedelta(minutes=15 * index),
                str(close),
            )
            for index, close in enumerate(closes)
        ]
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=TREND_ATR_CODE,
            entrypoints={"s1": "DefaultTrendAtr"},
        )
        runtime = create_live_runtime(
            spec,
            bars={("rb", "15m"): bars, ("rb", "1m"): _exec_bars(count=2000)},
        )
        assert isinstance(runtime, CodeLiveRuntime)
        result = runtime.replay()
        opens = [intent for intent in result.intents if intent.action == "OPEN"]
        assert opens, "默认模板应产生开仓 intent"
        assert opens[0].stop_loss_price is not None
        assert opens[0].quantity > 0

    def test_invalid_protection_price_rejects_open(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.open(bar.symbol, \"LONG\", lots=1, stop_loss=3600)\n"
        )
        runtime = self._runtime(code)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.intents == ()
        rejected = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("error_code") == "PROTECTION_INVALID"
        ]
        assert rejected


class _FakeSandbox:
    """替身 worker：记录父进程请求，按预置响应回传（不启动 bwrap）。"""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.worker_module = kwargs.get("worker_module")
        self.data_dir = kwargs.get("data_dir")
        self.init: dict[str, Any] | None = None
        self.responses: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        self.stopped = False

    async def start(self, payload: dict[str, Any]) -> None:
        self.init = payload

    async def next_message(self, **_kwargs: Any) -> dict[str, Any]:
        return {"type": "ready", "entrypoints": ["s1"]}

    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(payload)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def stop(self) -> None:
        self.stopped = True

    async def close(self) -> None:
        self.stopped = True


def _code_runtime() -> CodeLiveRuntime:
    signal = _bar("rb", 15, BASE, "3500")
    spec = _spec(
        plan=_plan(source="custom_code"),
        kind="CODE",
        source_code=TestCodeReplay.CODE,
        entrypoints={"s1": "S"},
    )
    runtime = create_live_runtime(
        spec, bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=30)}
    )
    assert isinstance(runtime, CodeLiveRuntime)
    return runtime


class TestCodeSandboxRuntime:
    @pytest.mark.asyncio
    async def test_start_payload_has_no_parent_exec_and_roundtrip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        created: list[_FakeSandbox] = []

        def factory(**kwargs: Any) -> _FakeSandbox:
            sandbox = _FakeSandbox(**kwargs)
            sandbox.responses = [
                {
                    "type": "result",
                    "rule_id": "s1",
                    "symbol": "rb",
                    "actions": [
                        {
                            "action": "OPEN",
                            "symbol": "rb",
                            "direction": "LONG",
                            "reason": "b",
                            "lots": 1,
                        }
                    ],
                    "logs": [],
                    "state": {"phase": "ARMED"},
                    "phase": "ARMED",
                    "reason": "b",
                    "error": None,
                    "private_access": False,
                }
            ]
            created.append(sandbox)
            return sandbox

        monkeypatch.setattr(strategy_live_runtime, "SandboxProcess", factory)
        runtime = _code_runtime()
        await runtime.start_code_sandbox()
        assert created and created[0].init is not None
        # C5 回归：CODE 启动必须显式使用 live_sandbox_worker，默认旧 strategy_worker
        # 会以 SDK v1 加载 SDK v2 源码 → 0 个 Strategy 子类。
        assert created[0].worker_module == "futures_trading.processes.live_sandbox_worker"
        assert created[0].data_dir is None
        init = created[0].init
        assert init["entrypoints"] == {"s1": "S"}
        assert "class S(Strategy)" in str(init["code"])
        assert runtime.sandbox_active is True

        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        await runtime.evaluate_signal_bar(signal, "s1")
        assert len(runtime.intents) == 1 and runtime.intents[0].action == "OPEN"
        assert runtime._states[("rb", "s1")]["phase"] == "ARMED"
        assert any(event.event_type == "PHASE_CHANGED" for event in runtime.events)
        request = created[0].requests[0]
        assert request["type"] == "bar" and request["rule_id"] == "s1"
        assert request["context"]["recovering"] is False
        await runtime.stop_code_sandbox()
        assert created[0].stopped is True
        assert runtime.sandbox_active is False

    @pytest.mark.asyncio
    async def test_timeout_terminates_worker_and_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sandboxes: list[_FakeSandbox] = []

        def factory(**kwargs: Any) -> _FakeSandbox:
            sandbox = _FakeSandbox(**kwargs)
            sandbox.responses = [TimeoutError()]
            sandboxes.append(sandbox)
            return sandbox

        monkeypatch.setattr(strategy_live_runtime, "SandboxProcess", factory)
        runtime = _code_runtime()
        await runtime.start_code_sandbox()
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        with pytest.raises(SandboxError, match="超时"):
            await runtime.evaluate_signal_bar(signal, "s1")
        assert sandboxes[0].stopped is True
        assert runtime.sandbox_active is False

    @pytest.mark.asyncio
    async def test_private_access_result_is_fatal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def factory(**_kwargs: Any) -> _FakeSandbox:
            sandbox = _FakeSandbox()
            sandbox.responses = [
                {
                    "type": "result",
                    "actions": [],
                    "state": {},
                    "private_access": True,
                    "error": "SDK_PRIVATE_ACCESS: ctx._runtime",
                }
            ]
            return sandbox

        monkeypatch.setattr(strategy_live_runtime, "SandboxProcess", factory)
        runtime = _code_runtime()
        await runtime.start_code_sandbox()
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
            await runtime.evaluate_signal_bar(signal, "s1")

    @pytest.mark.asyncio
    async def test_user_error_only_affects_symbol_rule(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def factory(**_kwargs: Any) -> _FakeSandbox:
            sandbox = _FakeSandbox()
            sandbox.responses = [
                {
                    "type": "result",
                    "actions": [],
                    "state": {},
                    "error": "ZeroDivisionError: division by zero",
                    "private_access": False,
                }
            ]
            return sandbox

        monkeypatch.setattr(strategy_live_runtime, "SandboxProcess", factory)
        runtime = _code_runtime()
        await runtime.start_code_sandbox()
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        await runtime.evaluate_signal_bar(signal, "s1")
        assert runtime.intents == ()
        assert runtime._states[("rb", "s1")]["error_state"] == "ERROR"
        assert any(
            event.event_type == "STATE_INVALID"
            and event.payload.get("error") == "RuntimeError"
            for event in runtime.events
        )

    @pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
    @pytest.mark.asyncio
    async def test_code_sandbox_real_bwrap_loads_entrypoints(self) -> None:
        """C5 真实冒烟：CodeLiveRuntime 用 live worker 启动并执行 SDK v2 入口。

        旧实现落到 ``strategy_worker``（SDK v1）→ 0 个 Strategy 子类、ready 变 error；
        本测试不 mock SandboxProcess，真实走 bwrap + live_sandbox_worker。
        """
        runtime = _code_runtime()
        try:
            await runtime.start_code_sandbox()
        except SandboxUnavailable as exc:
            pytest.skip(f"环境不支持 bwrap 沙箱：{exc}")
        try:
            assert runtime.sandbox_active is True
            signal = _bar("rb", 15, BASE, "3500")
            runtime.register_bar(signal)
            await runtime.evaluate_signal_bar(signal, "s1")
            assert [item.action for item in runtime.intents] == ["OPEN"]
        finally:
            await runtime.stop_code_sandbox()

    @pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
    @pytest.mark.asyncio
    async def test_code_sandbox_real_bwrap_1m_to_1m_next_bar(self) -> None:
        """C5 真实 CODE 1m→1m 冒烟：执行窗口紧邻 bar.ts+1m 且不被新信号取代。"""
        plan = _plan(source="custom_code", evaluation=["1m"])
        spec = _spec(
            plan=plan,
            kind="CODE",
            source_code=TestCodeReplay.CODE,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(
            spec, bars={("rb", "1m"): _exec_bars(count=5)}
        )
        assert isinstance(runtime, CodeLiveRuntime)
        try:
            await runtime.start_code_sandbox()
        except SandboxUnavailable as exc:
            pytest.skip(f"环境不支持 bwrap 沙箱：{exc}")
        try:
            first = _bar("rb", 1, BASE, "3500")
            runtime.register_bar(first)
            await runtime.evaluate_signal_bar(first, "s1")
            pending = runtime.pending_intents[0]
            assert pending.execution_open_ts == BASE + timedelta(minutes=1)

            second = _bar("rb", 1, BASE + timedelta(minutes=1), "3501")
            runtime.register_bar(second)
            handed = runtime.execution_window(second)
            assert [item.intent_key for item in handed] == [pending.intent_key]
            assert handed[0].status == "EXECUTING"

            # 同一根 1m bar 的新信号不得取代已进入执行窗口的旧 intent。
            await runtime.evaluate_signal_bar(second, "s1")
            assert len(runtime.intents) == 1
            assert runtime.intents[0].status == "EXECUTING"
            assert not any(
                event.event_type == "INTENT_SUPERSEDED" for event in runtime.events
            )
        finally:
            await runtime.stop_code_sandbox()


class TestB8C4LiveBlockAndDraining:
    """B8-C4：DRAINING/链路阻断只取消未执行 OPEN，CLOSE 与恢复语义保留。"""

    def _pending_open(self) -> Any:
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(
            spec, bars={("rb", "1m"): _exec_bars(count=20)}
        )
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intents = [item for item in runtime.intents if item.action == "OPEN"]
        assert len(intents) == 1
        assert intents[0].status in {"PENDING", "EXECUTING", "UNKNOWN"}
        return runtime, intents[0]

    def test_draining_cancels_pending_open_only(self) -> None:
        runtime, intent = self._pending_open()
        runtime.set_draining(True)
        current = {item.intent_key: item for item in runtime.intents}[intent.intent_key]
        assert current.status == "CANCELLED"
        assert current.cancel_reason == "DRAINING"
        assert any(event.event_type == "INTENT_CANCELLED" for event in runtime.events)
        # 重复设置不得重复取消/写事件。
        before = len(
            [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        )
        runtime.set_draining(True)
        after = len(
            [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        )
        assert before == after

    def test_live_block_cancels_open_and_recovers(self) -> None:
        runtime, intent = self._pending_open()
        assert runtime.set_live_blocked(
            "QUOTE_UNAVAILABLE", detail="rb/rb2510: unavailable"
        )
        assert runtime.live_block_reason == "QUOTE_UNAVAILABLE"
        current = {item.intent_key: item for item in runtime.intents}[intent.intent_key]
        assert current.status == "CANCELLED"
        assert current.cancel_reason == "QUOTE_UNAVAILABLE"
        assert any(event.event_type == "DATA_GAP" for event in runtime.events)
        # 幂等：同一原因重复设置不重复写事件。
        assert runtime.set_live_blocked("QUOTE_UNAVAILABLE") is False
        assert runtime.set_live_blocked(None)
        assert runtime.live_block_reason is None
        assert any(
            event.event_type == "DATA_GAP_RECOVERED" for event in runtime.events
        )

    def test_blocked_signal_does_not_create_open_intent(self) -> None:
        runtime = create_live_runtime(
            _spec(ir=_ir()), bars={("rb", "1m"): _exec_bars(count=20)}
        )
        runtime.set_live_blocked("DATA_GAP", detail="交易会话不可用")
        signal = _bar("rb", 15, BASE + timedelta(minutes=15), "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert [item for item in runtime.intents if item.action == "OPEN"] == []
        rejected = [
            event for event in runtime.events if event.event_type == "INTENT_REJECTED"
        ]
        assert rejected
        assert rejected[-1].payload.get("error_code") == "LIVE_FEED_UNAVAILABLE"

    def test_code_book_cancels_pending_open_only(self) -> None:
        created: list[Any] = []

        def emit(event_type: str, **kwargs: Any) -> None:
            created.append((event_type, kwargs))

        book = strategy_live_runtime.LiveIntentBook(
            instance_id="si-book",
            account_id=7,
            execution_timeframe="1m",
            execution_opens={"rb": [BASE, BASE + timedelta(minutes=1)]},
            emit=emit,
        )
        book.enable_live()
        book.create(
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
        )
        cancelled = book.cancel_pending_opens("DRAINING", BASE + timedelta(minutes=1))
        assert len(cancelled) == 1
        assert cancelled[0].status == "CANCELLED"
        assert cancelled[0].cancel_reason == "DRAINING"
        assert book.cancel_pending_opens("DRAINING", BASE) == []


class TestB8C4QuoteBlockIsolation:
    """P0：行情不可用按 (symbol, contract) 隔离，不波及其它品种。"""

    def _two_symbol_runtime(self) -> Any:
        spec = _spec(
            plan=_plan(["rb", "cu"]),
            ir=_ir(symbols=["rb", "cu"], rules=[_rule(symbols=["rb", "cu"])]),
        )
        runtime = create_live_runtime(
            spec,
            bars={
                ("rb", "1m"): _exec_bars("rb", count=20),
                ("cu", "1m"): _exec_bars("cu", count=20),
            },
        )
        for symbol in ("rb", "cu"):
            signal = _bar(symbol, 15, BASE, "3500")
            runtime.register_bar(signal)
            runtime.on_signal_bar(signal, "s1")
        return runtime

    def test_quote_block_only_cancels_matching_contract(self) -> None:
        runtime = self._two_symbol_runtime()
        opens = {item.symbol: item for item in runtime.intents if item.action == "OPEN"}
        assert set(opens) == {"rb", "cu"}
        assert runtime.set_quote_blocked(
            "rb", "rb2510", "QUOTE_UNAVAILABLE", detail="rb/rb2510: unavailable"
        )
        current = {
            item.symbol: item for item in runtime.intents if item.action == "OPEN"
        }
        assert current["rb"].status == "CANCELLED"
        assert current["rb"].cancel_reason == "QUOTE_UNAVAILABLE"
        # cu 的未执行开仓不受影响。
        assert current["cu"].status == "PENDING"
        assert runtime.quote_blocked_reason("rb", "rb2510") == "QUOTE_UNAVAILABLE"
        assert runtime.quote_blocked_reason("cu", "cu2510") is None
        assert runtime.live_block_reason == "QUOTE_UNAVAILABLE"
        assert any(
            event.event_type == "DATA_GAP"
            and event.payload.get("scope") == "quote"
            and event.symbol == "rb"
            for event in runtime.events
        )
        # 恢复只清除该合约；重复/恢复幂等。
        assert runtime.set_quote_blocked("rb", "rb2510", None)
        assert runtime.set_quote_blocked("rb", "rb2510", None) is False
        assert runtime.quote_blocked_reason("rb", "rb2510") is None
        assert any(
            event.event_type == "DATA_GAP_RECOVERED"
            and event.payload.get("scope") == "quote"
            for event in runtime.events
        )

    def test_quote_block_does_not_cancel_other_contract_on_same_symbol(self) -> None:
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(
            spec, bars={("rb", "1m"): _exec_bars("rb", count=20)}
        )
        signal = _bar("rb", 15, BASE, "3500", contract="rb2510")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.set_quote_blocked("rb", "rb2601", "QUOTE_UNAVAILABLE")
        open_intent = next(
            item for item in runtime.intents if item.action == "OPEN"
        )
        # 阻断的是另一个合约（换月后的合约），当前 intent 不取消。
        assert open_intent.status == "PENDING"


class TestB8CRollOwnership:
    """R-23.4：换月后普通 CLOSE 不得串到新主力合约，ownership 正常释放。

    换月事件用 ``RollEvent`` 构造，行情通过 bar 注入；不连 CTP/Redis/DB。
    """

    def _roll_event(self) -> RollEvent:
        return RollEvent(
            symbol="rb",
            ts=BASE + timedelta(minutes=2),
            old_contract="rb2510",
            new_contract="rb2601",
            old_price=Decimal("3600"),
            new_price=Decimal("2900"),
            source="l7_l8",
            verified=True,
        )

    def _machine_rule(self) -> dict[str, Any]:
        machine = {
            "initial": "FLAT",
            "states": {
                "FLAT": {
                    "on": [
                        {
                            "to": "LONG",
                            "when": _condition(tf="1m", cmp="GT", value="3000"),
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
                            "when": _condition(tf="1m", cmp="LT", value="3000"),
                            "actions": [{"type": "CLOSE", "scope": "rule"}],
                        }
                    ]
                },
            },
        }
        return _rule(
            timeframes=["1m"],
            evaluate_on=["1m"],
            conditions=_condition(tf="1m"),
            actions=[],
            state_machine=machine,
        )

    def _drive(
        self, runtime: Any, bars: list[Bar], rule_ids: tuple[str, ...]
    ) -> None:
        for item in bars:
            runtime.register_bar(item)
            for intent in runtime.execution_window(item):
                runtime.apply_execution_fill(
                    intent.intent_key,
                    quantity=Decimal("1"),
                    ts=item.ts + timedelta(minutes=item.interval_minutes),
                )
            for rule_id in rule_ids:
                runtime.on_signal_bar(item, rule_id)

    def test_roll_over_close_keeps_owned_contract(self) -> None:
        roll = self._roll_event()
        spec = _spec(
            plan=_plan(evaluation=["1m"]),
            ir=_ir(evaluation=["1m"], rules=[self._machine_rule()]),
        )
        bars = [
            _bar("rb", 1, BASE, "3600", contract=roll.old_contract),
            _bar("rb", 1, BASE + timedelta(minutes=1), "3600", contract=roll.old_contract),
            _bar("rb", 1, BASE + timedelta(minutes=2), "2900", contract=roll.new_contract),
            _bar("rb", 1, BASE + timedelta(minutes=3), "2900", contract=roll.new_contract),
        ]
        runtime = create_live_runtime(spec, bars={("rb", "1m"): bars})
        assert isinstance(runtime, IrLiveRuntime)
        self._drive(runtime, bars, ("s1",))

        closes = [item for item in runtime.intents if item.action == "CLOSE"]
        assert len(closes) == 1
        # 换月信号 bar 是新合约，但平仓必须回到 ownership 所在旧合约。
        assert closes[0].contract == roll.old_contract
        assert {item.contract for item in runtime.intents} == {roll.old_contract}
        released = [
            event
            for event in runtime.events
            if event.event_type == "OWNERSHIP_RELEASED"
        ]
        assert released and released[-1].payload["contract"] == roll.old_contract
        assert runtime.ownership_view == {}


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
class TestRealBwrapSecurityInjection:
    """R-23.5：真实 bwrap 注入（绕过 SDK 方法）必须被父进程拒绝且不产生订单。

    CODE 静态门禁只拦私有属性/动态调用；公开的 ``ctx.actions`` 是可变列表，
    用户可绕过 ``ctx.open`` 的校验直接塞 ``IntentAction``。真实沙箱只回传
    声明动作，所有 ownership/手数/风控仍由父进程复核——本类用真实 bwrap
    （不 mock ``SandboxProcess``）证明越权动作会被拒绝、不生成 intent/订单。
    """

    # 绕过 ctx.open 的 lots 校验，直接构造负数手数的 IntentAction。
    INJECT_LOTS_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(
                action="OPEN",
                symbol=bar.symbol,
                direction="LONG",
                reason="bypass",
                lots=-5,
            )
        )
"""

    # 规则 B 直接注入 OPEN，绕过 ctx.open 尝试抢占规则 A 同品种归属。
    INJECT_OPEN_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class A(Strategy):
    def on_bar(self, ctx, bar):
        ctx.open(bar.symbol, "LONG", lots=1, reason="normal")

class B(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(
                action="OPEN",
                symbol=bar.symbol,
                direction="LONG",
                reason="bypass",
                lots=1,
            )
        )
"""

    # 规则 B 直接发 CLOSE，尝试平掉规则 A 的归属。
    INJECT_CLOSE_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class A(Strategy):
    def on_bar(self, ctx, bar):
        if ctx.position(bar.symbol) is None:
            ctx.open(bar.symbol, "LONG", lots=1, reason="normal")

class B(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(action="CLOSE", symbol=bar.symbol, reason="bypass")
        )
"""

    # 直接写运行态字段（data_gap/machine_state/error_state）尝试伪装状态。
    INJECT_STATE_CODE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.save_state(
            {
                "data_gap": True,
                "machine_state": "LONG",
                "error_state": "ERROR",
                "custom": "ok",
            }
        )
"""

    async def _started(
        self,
        code: str,
        *,
        plan: dict[str, Any] | None = None,
        entrypoints: dict[str, str] | None = None,
    ) -> CodeLiveRuntime:
        plan = plan or _plan(source="custom_code")
        spec = _spec(
            plan=plan,
            kind="CODE",
            source_code=code,
            entrypoints=entrypoints or {"s1": "S"},
        )
        runtime = create_live_runtime(
            spec, bars={("rb", "1m"): _exec_bars(count=40)}
        )
        assert isinstance(runtime, CodeLiveRuntime)
        try:
            await runtime.start_code_sandbox()
        except SandboxUnavailable as exc:
            pytest.skip(f"环境不支持 bwrap 沙箱：{exc}")
        return runtime

    # 已保存/被篡改的旧代码可能绕过保存门禁进入运行时；worker 启动时仍会
    # 执行同一静态校验，私有属性代码必须 fail-closed，不能创建实例。
    PRIVATE_ACCESS_CODE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx._runtime
"""

    @pytest.mark.asyncio
    async def test_real_bwrap_private_access_code_never_starts(self) -> None:
        from dataclasses import replace

        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=TestCodeReplay.CODE,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(
            replace(spec, code=self.PRIVATE_ACCESS_CODE),
            bars={("rb", "1m"): _exec_bars(count=20)},
        )
        assert isinstance(runtime, CodeLiveRuntime)
        try:
            with pytest.raises(SandboxError, match="初始化失败"):
                await runtime.start_code_sandbox()
        finally:
            await runtime.stop_code_sandbox()
        # 沙箱未激活、没有 intent（因此没有订单可发布）。
        assert runtime.sandbox_active is False
        assert runtime.intents == ()

    @pytest.mark.asyncio
    async def test_real_bwrap_action_injection_cannot_bypass_lots(self) -> None:
        runtime = await self._started(self.INJECT_LOTS_CODE)
        try:
            signal = _bar("rb", 15, BASE, "3500")
            runtime.register_bar(signal)
            await runtime.evaluate_signal_bar(signal, "s1")
            # 父进程复核 lots：拒绝且不创建任何 intent（因此无订单可发布）。
            assert runtime.intents == ()
            assert runtime.pending_intents == ()
            rejected = [
                event
                for event in runtime.events
                if event.event_type == "INTENT_REJECTED"
            ]
            assert rejected
            assert rejected[-1].payload.get("error_code") == "LOTS_INVALID"
        finally:
            await runtime.stop_code_sandbox()

    @pytest.mark.asyncio
    async def test_real_bwrap_direct_open_cannot_steal_ownership(self) -> None:
        runtime = await self._started(
            self.INJECT_OPEN_CODE,
            plan=_plan(rule_ids=["s1", "s2"], source="custom_code"),
            entrypoints={"s1": "A", "s2": "B"},
        )
        try:
            signal = _bar("rb", 15, BASE, "3500")
            runtime.register_bar(signal)
            await runtime.evaluate_signal_bar(signal, "s1")
            await runtime.evaluate_signal_bar(signal, "s2")
            pending = runtime.pending_intents
            assert [intent.rule_id for intent in pending] == ["s1"]
            blocked = [
                event
                for event in runtime.events
                if event.event_type == "POSITION_HELD_BLOCKED"
                and event.rule_id == "s2"
            ]
            assert blocked
            assert blocked[-1].payload.get("owner_rule") == "s1"
        finally:
            await runtime.stop_code_sandbox()

    @pytest.mark.asyncio
    async def test_real_bwrap_direct_close_cannot_touch_other_rule(self) -> None:
        runtime = await self._started(
            self.INJECT_CLOSE_CODE,
            plan=_plan(rule_ids=["s1", "s2"], source="custom_code"),
            entrypoints={"s1": "A", "s2": "B"},
        )
        try:
            execution = _exec_bars(count=40)
            first = _bar("rb", 15, BASE, "3500")
            second = _bar("rb", 15, BASE + timedelta(minutes=15), "3510")
            runtime.register_bar(first)
            await runtime.evaluate_signal_bar(first, "s1")
            open_intent = runtime.pending_intents[0]
            runtime.apply_fill(open_intent.intent_key, ts=execution[16].ts)
            assert runtime.ownership_view["rb"].rule_id == "s1"
            # 规则 B 注入 CLOSE：父进程按本规则 ownership 拒绝，A 的仓位不动。
            runtime.register_bar(second)
            await runtime.evaluate_signal_bar(second, "s2")
            assert runtime.ownership_view["rb"].rule_id == "s1"
            assert runtime.pending_intents == ()
            rejected = [
                event
                for event in runtime.events
                if event.event_type == "INTENT_REJECTED" and event.rule_id == "s2"
            ]
            assert rejected
            assert rejected[-1].payload.get("error_code") == "NO_POSITION"
        finally:
            await runtime.stop_code_sandbox()

    @pytest.mark.asyncio
    async def test_real_bwrap_state_injection_cannot_flip_runtime_guard(self) -> None:
        runtime = await self._started(self.INJECT_STATE_CODE)
        try:
            signal = _bar("rb", 15, BASE, "3500")
            runtime.register_bar(signal)
            await runtime.evaluate_signal_bar(signal, "s1")
            state = runtime._states[("rb", "s1")]  # noqa: SLF001
            # data_gap/machine_state/error_state 由父进程/ runtime 独占，
            # worker 回传值不得覆盖；用户自定义字段仍可保存。
            assert not bool(state.get("data_gap", False))
            assert state.get("machine_state") is None
            assert state.get("error_state") is None
            assert state.get("custom") == "ok"
            assert runtime.intents == ()
        finally:
            await runtime.stop_code_sandbox()


class TestLiveRollSeriesShift:
    """路 A Q3③：实盘指标窗口后复权——seed 精确复权 + 换月日首根增量平移。

    与 strategy_core 的装配一致：seed 段只吸收 td <= seed 最新交易日的事件
    （此处 seed 最新 td = 01-06 < 事件 td 01-07 → 全部延迟），事件在换月
    交易日首根 bar 注册前对整个窗口平移；平移后的窗口 == RollBook.adjust_bars
    对全量原始序列的结果（INV-ADJ-3，与内置 engine / CODE 回测同源）。
    """

    GAP = Decimal("48")

    CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        pass\n"
    )

    def _raw_bars(self) -> list[Bar]:
        prices = [
            (datetime(2026, 1, 5, 9, 0), "3100"),
            (datetime(2026, 1, 5, 9, 1), "3101"),
            (datetime(2026, 1, 5, 21, 0), "3110"),
            (datetime(2026, 1, 5, 21, 1), "3111"),
            (datetime(2026, 1, 6, 9, 0), "3120"),
            (datetime(2026, 1, 6, 9, 1), "3121"),
            (datetime(2026, 1, 6, 21, 0), "3168"),
            (datetime(2026, 1, 6, 21, 1), "3169"),
        ]
        return [_bar("rb", 1, ts, price) for ts, price in prices]

    def _event(self) -> RollEvent:
        return RollEvent(
            symbol="rb",
            ts=datetime(2026, 1, 7, 9, 0),
            old_contract="rb2510",
            new_contract="rb2605",
            old_price=Decimal("3120"),
            new_price=Decimal("3168"),
            verified=True,
        )

    def _adjuster(self) -> Any:
        # difference 平移路径保留显式覆盖；ratio 默认另有专项用例。
        adjuster = LiveRollAdjuster("rb", [self._event()], mode="difference")
        adjuster.mark_seeded(trading_day_of(datetime(2026, 1, 6, 9, 1)))
        return adjuster

    def test_ir_shift_equals_adjust_bars(self) -> None:
        raw = self._raw_bars()
        seed, live_bars = raw[:6], raw[6:]
        condition = {
            "op": "CMP",
            "left": {
                "kind": "INDICATOR",
                "name": "atr",
                "params": {"period": 2},
                "tf": "1m",
            },
            "cmp": "GT",
            "right": {"kind": "CONST", "value": "0"},
        }
        spec = _spec(
            plan=_plan(evaluation=["1m"]),
            ir=_ir(
                evaluation=["1m"],
                rules=[_rule(timeframes=["1m"], evaluate_on=["1m"], conditions=condition)],
            ),
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): seed})
        runtime.seed_history({("rb", "1m"): seed})

        pending = self._adjuster().on_bar_trading_day(
            trading_day_of(live_bars[0].ts)
        )
        assert pending == [(self._event(), {"offset": self.GAP})]
        shifted = runtime.shift_symbol_history("rb", **pending[0][1])
        assert shifted == len(seed)
        for bar in live_bars:
            assert runtime.register_bar(bar)

        expected = RollBook({"rb": [self._event()]}).adjust_bars(
            raw, mode="difference"
        )
        stored = runtime._closed[("rb", "1m")]
        assert len(stored) == len(expected)
        for got, want in zip(stored, expected, strict=False):
            assert got.ts == want.ts
            assert got.open == want.open
            assert got.high == want.high
            assert got.low == want.low
            assert got.close == want.close
            assert got.adj == want.adj
        # 指标序列重建：series 值 == 对 adj 期望序列的全新重放（换月点连续）
        assert len(runtime._series) == 1
        for series in runtime._series.values():
            assert series.name == "atr"
            fresh = _IndicatorSeries(series.name, series.params, series.interval_minutes)
            window: list[Bar] = []
            for bar in expected:
                window.append(bar)
                fresh.append(window)
            assert series.values == fresh.values

    def test_code_shift_rebuilds_indicator_state(self) -> None:
        raw = self._raw_bars()
        seed, live_bars = raw[:6], raw[6:]
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=self.CODE,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): seed})
        runtime.seed_history({("rb", "1m"): seed})
        params_key = (("period", "2"),)
        key = ("rb", "1m", "atr", params_key)
        runtime._indicator_states[key] = {}

        pending = self._adjuster().on_bar_trading_day(
            trading_day_of(live_bars[0].ts)
        )
        runtime.shift_symbol_history("rb", **pending[0][1])

        # 增量状态重放 == 对 adj 期望序列（seed 段）的全新演进；prev 语义连续
        expected = RollBook({"rb": [self._event()]}).adjust_bars(
            raw, mode="difference"
        )
        state = runtime._indicator_states[key]
        fresh_state: dict[str, object] = {}
        window: list[Bar] = []
        values: list[Decimal] = []
        for bar in expected[: len(seed)]:
            window.append(bar)
            value = compute_indicator("atr", {"period": 2}, window, fresh_state)
            if value is not None:
                values.append(value)
        assert state == fresh_state
        assert runtime._indicator_prev[key] == values[-2]
        assert runtime._indicator_cache.get(key) is None

        for bar in live_bars:
            assert runtime.register_bar(bar)
        stored = runtime._closed[("rb", 1)]
        assert [(bar.ts, bar.close, bar.adj) for bar in stored] == [
            (bar.ts, bar.close, bar.adj) for bar in expected
        ]

    def test_adjuster_seed_absorbs_past_events(self) -> None:
        """mark_seeded 之后的过事件不再触发；未来事件延迟到其交易日首根。"""
        second = RollEvent(
            symbol="rb",
            ts=datetime(2026, 3, 5, 9, 0),
            old_contract="rb2605",
            new_contract="rb2610",
            old_price=Decimal("3200"),
            new_price=Decimal("3220"),
        )
        adjuster = LiveRollAdjuster(
            "rb", [self._event(), second], mode="difference"
        )
        adjuster.mark_seeded(trading_day_of(datetime(2026, 1, 8, 9, 0)))
        assert adjuster.on_bar_trading_day(
            trading_day_of(datetime(2026, 1, 9, 9, 0))
        ) == []
        assert adjuster.on_bar_trading_day(
            trading_day_of(datetime(2026, 3, 5, 21, 0))
        ) == [(second, {"offset": Decimal("20")})]
        assert adjuster.on_bar_trading_day(
            trading_day_of(datetime(2026, 3, 6, 9, 0))
        ) == []

    def test_adjuster_ratio_mode_factor(self) -> None:
        adjuster = LiveRollAdjuster("rb", [self._event()], mode="ratio")
        adjuster.mark_seeded(None)
        pending = adjuster.on_bar_trading_day(trading_day_of(datetime(2026, 1, 6, 21, 0)))
        assert pending == [
            (self._event(), {"factor": Decimal("3168") / Decimal("3120")})
        ]

    def test_ir_shift_ratio_default_matches_adjust_bars(self) -> None:
        """ratio 默认（2026-11-27）：seed 段按 ratio 精确复权 + 换月首根
        factor 增量平移，与 adjust_bars 全量重算逐位一致（含 adj_factor）。"""
        raw = self._raw_bars()
        seed, live_bars = raw[:6], raw[6:]
        spec = _spec(
            plan=_plan(evaluation=["1m"]),
            ir=_ir(evaluation=["1m"], rules=[_rule(timeframes=["1m"], evaluate_on=["1m"])]),
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): seed})
        runtime.seed_history({("rb", "1m"): seed})

        adjuster = LiveRollAdjuster("rb", [self._event()])  # 默认 ratio
        pending = adjuster.on_bar_trading_day(trading_day_of(live_bars[0].ts))
        factor = self._event().new_price / self._event().old_price
        assert pending == [(self._event(), {"factor": factor})]
        shifted = runtime.shift_symbol_history("rb", **pending[0][1])
        assert shifted == len(seed)
        for bar in live_bars:
            assert runtime.register_bar(bar)

        expected = RollBook({"rb": [self._event()]}).adjust_bars(raw)  # 默认 ratio
        stored = runtime._closed[("rb", "1m")]
        assert len(stored) == len(expected)
        for got, want in zip(stored, expected, strict=False):
            assert (got.ts, got.open, got.high, got.low, got.close, got.adj) == (
                want.ts,
                want.open,
                want.high,
                want.low,
                want.close,
                want.adj,
            )
            # 同段因子恒定：seed 旧段 factor=new/old，新段（真实价）恒 1
            assert got.adj_factor == want.adj_factor
        assert Decimal(stored[0].adj_factor) == factor
        assert stored[-1].adj_factor == Decimal("1")

    def test_uppercase_event_key_resolves_for_lowercase_symbol(self) -> None:
        """B-2：实盘平移路径的大写事件 key 判别力。

        事件文件 CZCE key 为大写（``TA``），实例 symbol 是小写（``ta``）：
        ``RollBook._key_for`` 大小写兜底必须命中，且换月交易日首根 bar
        触发 ``LiveRollAdjuster`` 平移（与 rb 用例同形状，仅大小写不同）。
        """
        event = RollEvent(
            symbol="TA",
            ts=datetime(2026, 1, 7, 9, 0),
            old_contract="TA501",
            new_contract="TA505",
            old_price=Decimal("5000"),
            new_price=Decimal("5048"),
            verified=True,
        )
        book = RollBook({"TA": [event]})
        events = book.events("ta")  # 实例 symbol 小写，事件文件 key 大写
        assert len(events) == 1
        assert events[0].symbol == "TA"
        adjuster = LiveRollAdjuster("ta", events, mode="difference")
        adjuster.mark_seeded(trading_day_of(datetime(2026, 1, 6, 9, 1)))
        pending = adjuster.on_bar_trading_day(
            trading_day_of(datetime(2026, 1, 7, 9, 0))
        )
        assert pending == [(event, {"offset": self.GAP})]


class TestProtectiveUpdateRuntime:
    """R-08：父进程解析/执行 PROTECTIVE_UPDATE，失败写事件但不中断整根 bar。"""

    CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        ctx.update_protective(\n"
        "            bar.symbol, 'STOP_LOSS', trigger_price=3490, quantity=1\n"
        "        )\n"
    )

    @staticmethod
    def _protective_runtime(
        account_id: int | None = 7, *, source_code: str | None = None
    ) -> CodeLiveRuntime:
        signal = _bar("rb", 15, BASE, "3500")
        spec = load_live_spec(
            instance_id="si-protective",
            kind="CODE",
            plan=_plan(source="custom_code"),
            source_code=source_code or TestCodeReplay.CODE,
            code_entrypoints={"s1": "S"},
            account_id=account_id,
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
        )
        runtime = create_live_runtime(
            spec,
            bars={
                ("rb", "15m"): [signal],
                ("rb", "1m"): _exec_bars(count=30),
            },
        )
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    @staticmethod
    def _seed_ownership(runtime: CodeLiveRuntime) -> Bar:
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        pending = runtime.pending_intents[0]
        runtime.apply_fill(pending.intent_key, ts=BASE + timedelta(minutes=16))
        assert runtime.ownership_view["rb"].contract == "rb2510"
        return signal

    def test_signal_request_parses_update_and_marks_invalid(self) -> None:
        request = strategy_live_runtime._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "stop_loss",
                "trigger_price": "3490",
                "quantity": 2,
                "reason": "tighten",
            }
        )
        assert request.error is None
        assert request.symbol == "rb"
        assert request.kind == "STOP_LOSS"
        assert request.trigger_price == Decimal("3490")
        assert request.quantity == Decimal("2")

        missing = strategy_live_runtime._signal_request(
            {"action": "PROTECTIVE_UPDATE", "symbol": "rb", "kind": "STOP_LOSS"}
        )
        assert missing.error and "至少需要" in missing.error
        bad_kind = strategy_live_runtime._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "BREAKEVEN",
                "trigger_price": "3490",
            }
        )
        assert bad_kind.error and "kind" in bad_kind.error
        bad_qty = strategy_live_runtime._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "quantity": "0.5",
            }
        )
        assert bad_qty.error and "quantity" in bad_qty.error

    def test_sync_replay_rejects_protective_update_explicitly(self) -> None:
        runtime = self._protective_runtime(source_code=self.CODE)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        rejected = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert rejected
        assert (
            rejected[-1].payload.get("error_code")
            == "PROTECTIVE_UPDATE_UNAVAILABLE"
        )

    @pytest.mark.asyncio
    async def test_update_uses_frozen_instance_and_account(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        calls: list[dict[str, Any]] = []

        async def fake_update(**kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            return {"changed": True}

        async def fake_record(**kwargs: Any) -> None:
            calls.append({"rejected": kwargs})

        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "update_strategy_protective_order",
            fake_update,
        )
        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        request = strategy_live_runtime._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "trigger_price": "3490",
                "quantity": 1,
                "reason": "tighten",
            }
        )
        await runtime._handle_protective_updates(
            [request], "rb", "s1", signal, BASE + timedelta(minutes=15)
        )
        assert calls == [
            {
                "instance_id": runtime.spec.instance_id,
                "account_id": runtime.spec.account_id,
                "contract": "rb2510",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "trigger_price": Decimal("3490"),
                "quantity": Decimal("1"),
                "reason": "tighten",
            }
        ]
        assert not any(
            event.event_type == "INTENT_REJECTED" for event in runtime.events
        )

    @pytest.mark.asyncio
    async def test_failure_writes_event_and_risk_with_p1(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        rejected: list[dict[str, Any]] = []

        async def fake_update(**kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
            raise strategy_live_runtime.protective_service.ProtectiveError(
                404,
                "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND",
                "未找到本实例可更新的 ARMED 保护单",
            )

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "update_strategy_protective_order",
            fake_update,
        )
        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        # 同一根 bar 的后续 CANCEL 动作仍会被处理（失败不抛异常）。
        await runtime._apply_worker_result(
            "s1",
            "rb",
            signal,
            BASE + timedelta(minutes=15),
            {
                "actions": [
                    {
                        "action": "PROTECTIVE_UPDATE",
                        "symbol": "rb",
                        "kind": "STOP_LOSS",
                        "trigger_price": "3490",
                    },
                    {
                        "action": "CANCEL",
                        "symbol": "rb",
                        "intent_id": None,
                    },
                ]
            },
        )
        events = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert events
        assert (
            events[-1].payload.get("error_code")
            == "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND"
        )
        assert rejected and rejected[0]["severity"] == "P1"
        assert rejected[0]["reason_code"] == "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_identity_mismatch_is_p0(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        rejected: list[dict[str, Any]] = []

        async def fake_update(**kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
            raise strategy_live_runtime.protective_service.ProtectiveError(
                409,
                strategy_live_runtime.protective_service.PROTECTIVE_STRATEGY_IDENTITY_MISMATCH,
                "保护单归属与策略实例不一致，拒绝更新",
                protective_id="po-other",
            )

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "update_strategy_protective_order",
            fake_update,
        )
        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        request = strategy_live_runtime._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "trigger_price": "3490",
            }
        )
        await runtime._handle_protective_updates(
            [request], "rb", "s1", signal, BASE + timedelta(minutes=15)
        )
        assert rejected and rejected[0]["severity"] == "P0"
        assert rejected[0]["protective_id"] == "po-other"

    @pytest.mark.asyncio
    async def test_missing_account_rejects_without_service_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = self._protective_runtime(account_id=None)
        signal = _bar("rb", 15, BASE, "3500")
        rejected: list[dict[str, Any]] = []

        async def forbidden(**kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
            raise AssertionError("无账号/归属时不得调用保护单服务")

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "update_strategy_protective_order",
            forbidden,
        )
        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        request = strategy_live_runtime._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "trigger_price": "3490",
            }
        )
        await runtime._handle_protective_updates(
            [request], "rb", "s1", signal, BASE + timedelta(minutes=15)
        )
        assert rejected and rejected[0]["reason_code"] == (
            "PROTECTIVE_STRATEGY_UPDATE_NO_ACCOUNT"
        )

    @pytest.mark.asyncio
    async def test_symbol_mismatch_is_rejected_without_service_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P2：请求品种与当前 bar 品种不一致时拒绝，不更新当前品种。"""
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        rejected: list[dict[str, Any]] = []

        async def forbidden(**kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
            raise AssertionError("品种不一致时不得调用保护单服务")

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "update_strategy_protective_order",
            forbidden,
        )
        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        request = strategy_live_runtime._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "hc",
                "kind": "STOP_LOSS",
                "trigger_price": "3490",
            }
        )
        await runtime._handle_protective_updates(
            [request], "rb", "s1", signal, BASE + timedelta(minutes=15)
        )
        assert rejected and rejected[0]["reason_code"] == (
            "PROTECTIVE_SYMBOL_MISMATCH"
        )
        assert rejected[0]["symbol"] == "hc"
        events = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert events
        assert events[-1].payload.get("error_code") == "PROTECTIVE_SYMBOL_MISMATCH"

    @pytest.mark.asyncio
    async def test_invalid_update_in_same_bar_keeps_valid_actions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P1：同 bar 的合法 OPEN 保留，只有带 error 的 update 被拒绝。"""
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        rejected: list[dict[str, Any]] = []
        handled: list[strategy_live_runtime._SignalRequest] = []

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        def fake_handle(
            requests: list[strategy_live_runtime._SignalRequest],
            *args: Any,  # noqa: ARG001 - 只需截获请求，其余参数不参与
        ) -> None:
            handled.extend(requests)

        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        monkeypatch.setattr(runtime, "_handle_requests", fake_handle)
        await runtime._apply_worker_result(
            "s1",
            "rb",
            signal,
            BASE + timedelta(minutes=15),
            {
                "actions": [
                    {
                        "action": "OPEN",
                        "symbol": "rb",
                        "direction": "LONG",
                        "lots": 1,
                        "stop_loss": None,
                        "take_profit": None,
                        "intent_id": None,
                        "kind": None,
                        "trigger_price": None,
                        "quantity": None,
                        "error": None,
                    },
                    {
                        "action": "PROTECTIVE_UPDATE",
                        "symbol": "rb",
                        "kind": "STOP_LOSS",
                        "trigger_price": None,
                        "quantity": None,
                        "error": "quantity 必须为正整数",
                    },
                ]
            },
        )
        assert [request.action for request in handled] == ["OPEN"]
        assert rejected and rejected[0]["reason_code"] == (
            "PROTECTIVE_UPDATE_INVALID"
        )
        events = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert events
        assert events[-1].payload.get("error_code") == "PROTECTIVE_UPDATE_INVALID"

    @pytest.mark.asyncio
    async def test_worker_update_persists_real_pg_and_manual_patch_is_409(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """E12-4-05 PASS(SIM)：on_bar→worker→父进程→真实 PG 更新自身 ARMED 单。

        覆盖边界：
        - ``LiveCodeWorker`` 在测试进程内真实执行 ``ctx.update_protective``（非 bwrap）；
          产出 actions 后走生产父进程 ``_apply_worker_result`` → ``_signal_request``
          → ``_handle_protective_updates`` → 真实 ``protective_order_service``；
        - 真实 PG 建 owner/account/instance/version/父单/成交/ARMED 保护单；
        - 唯一 mock 是 ``_broker_position_snapshot``（柜台 CTP 快照外部依赖），
          与现有保护单测试同口径，服务/审计/状态机全部真实执行；
        - 断言价格+数量落库、``protective.update`` 审计、同值 ``changed=false``、
          人工 PATCH 仍 409 ``PROTECTIVE_STRATEGY_MANAGED``、无 RiskEvent/拒绝事件。
        """
        instance_id = "si-protective"
        protective_id = "po-b4-strategy"
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.update_protective(\n"
            "            bar.symbol, 'STOP_LOSS', trigger_price=3490, quantity=2,\n"
            "            reason='tighten',\n"
            "        )\n"
        )

        async with db.session() as session:
            owner = WebUser(
                username="b4-protective-owner",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(owner)
            await session.flush()
            account = TradeAccount(
                owner_id=owner.id,
                name="B4-PROTECTIVE",
                broker_id="9999",
                user_id="b4-protective",
                encrypted_password="x",
                app_id="",
                encrypted_auth_code="",
                md_front="tcp://b4",
                trade_front="tcp://b4",
            )
            session.add(account)
            await session.flush()
            strategy = Strategy(
                strategy_id="stg-b4-protective",
                name="stg-b4-protective",
                owner_id=owner.id,
                type="USER",
                universe=["rb"],
                status="READY",
            )
            session.add(strategy)
            await session.flush()
            version = StrategyVersion(
                strategy_pk=strategy.id,
                version=1,
                params={},
                kind="CODE",
            )
            session.add(version)
            await session.flush()
            instance = StrategyInstance(
                instance_id=instance_id,
                owner_id=owner.id,
                strategy_pk=strategy.id,
                strategy_version_pk=version.id,
                param_version=1,
                mode="SIM",
                account_id=account.id,
                execution_environment="SIM",
                status="RUNNING",
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                runtime_kind="CODE",
            )
            session.add(instance)
            await session.flush()
            parent = Order(
                order_id="b4-protective-parent",
                idempotency_key="b4-protective-parent",
                account_id=account.id,
                instance_id=instance_id,
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("2"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="FILLED",
                filled_quantity=Decimal("2"),
            )
            session.add(parent)
            await session.flush()
            session.add(
                Trade(
                    order_pk=parent.id,
                    account_id=account.id,
                    quantity=Decimal("2"),
                    price=Decimal("3500"),
                    trade_id="B4-PROTECTIVE-T1",
                    ts=datetime(2026, 1, 5, 9, 0, tzinfo=UTC),
                )
            )
            await session.flush()
            protective = ProtectiveOrder(
                protective_id=protective_id,
                owner_id=owner.id,
                account_id=account.id,
                instance_id=instance_id,
                parent_order_id="b4-protective-parent",
                contract="rb2510",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("3480"),
                trigger_when="LTE",
                quantity=Decimal("1"),
                trailing_mode="NONE",
                status="ARMED",
                created_by="system",
            )
            session.add(protective)
            await session.flush()
            account_id = int(account.id)
            protective_pk = int(protective.id)

        # 真实 service 指向测试库；柜台持仓快照是唯一外部依赖替身（无 CTP）。
        monkeypatch.setattr(strategy_live_runtime.protective_service, "database", db)

        async def _snapshot(
            _account_id: int,
        ) -> tuple[list[dict[str, Any]], str, str]:
            return [
                {"InstrumentID": "rb2510", "PosiDirection": "2", "Position": "2"}
            ], strategy_live_runtime.protective_service.SNAPSHOT_OK, ""

        monkeypatch.setattr(
            strategy_live_runtime.protective_service,
            "_broker_position_snapshot",
            _snapshot,
        )

        runtime = self._protective_runtime(account_id=account_id)
        signal = self._seed_ownership(runtime)
        assert runtime.ownership_view["rb"].contract == "rb2510"

        # 真实执行策略 on_bar（进程内 worker，非 bwrap），产出 PROTECTIVE_UPDATE。
        worker = LiveCodeWorker(
            {
                "instance_id": instance_id,
                "code": code,
                "entrypoints": {"s1": "S"},
                "params": {},
                "state": {},
                "symbols": ["rb"],
                "evaluation_timeframes": ["15m"],
                "history": [],
            }
        )
        result = worker.handle_bar(
            {
                "type": "bar",
                "rule_id": "s1",
                "symbol": "rb",
                "bar": bar_to_payload(signal),
                "context": {"positions": [], "orders": [], "state": {}},
            }
        )
        assert result["error"] is None
        actions = result.get("actions")
        assert isinstance(actions, list) and actions
        first_action = actions[0]
        assert isinstance(first_action, dict)
        assert first_action["action"] == "PROTECTIVE_UPDATE"
        assert first_action["quantity"] == 2

        close_ts = BASE + timedelta(minutes=15)
        await runtime._apply_worker_result("s1", "rb", signal, close_ts, result)

        async with db.session() as session:
            row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.protective_id == protective_id
                    )
                )
            ).scalar_one()
            assert row.trigger_price == Decimal("3490")
            assert row.quantity == Decimal("2")
            assert row.status == "ARMED"
            audits = list(
                (
                    await session.execute(
                        select(AuditLog)
                        .where(AuditLog.action == "protective.update")
                        .order_by(AuditLog.id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits) == 1
            detail = audits[0].detail
            assert audits[0].actor == instance_id
            assert detail["source"] == "strategy"
            assert detail["strategy_instance_id"] == instance_id
            assert detail["protective_id"] == protective_id
            assert Decimal(detail["before_trigger_price"]) == Decimal("3480")
            assert Decimal(detail["after_trigger_price"]) == Decimal("3490")
            assert Decimal(detail["before_quantity"]) == Decimal("1")
            assert Decimal(detail["after_quantity"]) == Decimal("2")
            assert detail["changed"] is True

        # 同值二次更新：成功写审计但 changed=false，不产生副作用。
        result_same = worker.handle_bar(
            {
                "type": "bar",
                "rule_id": "s1",
                "symbol": "rb",
                "bar": bar_to_payload(signal),
                "context": {"positions": [], "orders": [], "state": {}},
            }
        )
        await runtime._apply_worker_result("s1", "rb", signal, close_ts, result_same)

        async with db.session() as session:
            row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.protective_id == protective_id
                    )
                )
            ).scalar_one()
            assert row.trigger_price == Decimal("3490")
            assert row.quantity == Decimal("2")
            audits = list(
                (
                    await session.execute(
                        select(AuditLog)
                        .where(AuditLog.action == "protective.update")
                        .order_by(AuditLog.id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits) == 2
            assert audits[1].detail["changed"] is False

        # 人工 API 对策略维护单仍 409，且不改 DB。
        with pytest.raises(HTTPException) as exc:
            await protective_router.patch(
                protective_pk,
                protective_router.ProtectivePatch(trigger_price=Decimal("3470")),
                owner,
            )
        assert exc.value.status_code == 409
        detail = exc.value.detail
        assert isinstance(detail, dict)
        assert detail["code"] == "PROTECTIVE_STRATEGY_MANAGED"
        async with db.session() as session:
            row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.protective_id == protective_id
                    )
                )
            ).scalar_one()
            assert row.trigger_price == Decimal("3490")
            assert row.quantity == Decimal("2")
            risk_events = list(
                (await session.execute(select(RiskEvent))).scalars().all()
            )
            assert risk_events == []

        rejected = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert rejected == []
