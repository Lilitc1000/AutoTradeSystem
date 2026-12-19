"""F-82 A1-6b：PENDING 创建、跳空执行、ATR14 快照与重复保护（纯单测）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.strategy.backtest.signal_pipeline import SignalOutcome
from futures_trading.trading.application.strategy.live.strategy_runtime import (
    DEFAULT_GAP_ATR_MULT,
    DEFAULT_GAP_PCT,
    RISK_PENDING_ACCOUNT_MISMATCH,
    RISK_PENDING_EXPIRED,
    RISK_PENDING_GAP_EXCEEDED,
    RISK_PENDING_GAP_UNVERIFIABLE,
    RISK_PENDING_MERGED,
    RISK_PENDING_REJECTED,
    RISK_PENDING_STOP_INVALID,
    RISK_PENDING_SUPERSEDED,
    StrategyRuntime,
)
from futures_trading.trading.application.strategy.live.strategy_runtime_helpers import _wilder_atr14
from futures_trading.trading.application.strategy.live.strategy_runtime_types import _PendingSignal

# 只在第一根 bar 产信号：便于隔离「PENDING 执行」与「本根新信号」两条路径。
FIRST_ONLY_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.state().get("entered"):
            return
        if ctx.position("rb") is None:
            ctx.open("rb", "LONG", lots=1, reason="entry")
            ctx.save_state({**ctx.state(), "entered": True})
"""

NOOP_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        pass
"""

CLOSE_ONCE_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.state().get("exited"):
            return
        if ctx.position("rb") is not None:
            ctx.close("rb", reason="exit")
            ctx.save_state({**ctx.state(), "exited": True})
"""


def _bar(
    ts: datetime,
    *,
    open_: str = "3500",
    high: str = "3510",
    low: str = "3490",
    close: str = "3500",
    contract: str = "rb2510",
    final: bool = True,
) -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=15,
        ts=ts,
        open=Price(Decimal(open_)),
        high=Price(Decimal(high)),
        low=Price(Decimal(low)),
        close=Price(Decimal(close)),
        volume=Quantity(Decimal("100")),
        contract=contract,
        final=final,
    )


def _history(count: int = 20) -> list[Bar]:
    """20 根 TR=20 的稳定历史 → Wilder ATR14 = 20。"""
    start = datetime(2026, 1, 5, 9, 0)
    return [
        _bar(
            start + timedelta(minutes=15 * index),
            open_="3500",
            high="3510",
            low="3490",
            close="3500",
        )
        for index in range(count)
    ]


# 15:00 收盘时刻不可交易（半开区间）→ 必为 PENDING。
SIGNAL_TS = datetime(2026, 1, 5, 14, 45)
# 次日 09:15 可交易 → 执行 PENDING。
EXEC_TS = datetime(2026, 1, 6, 9, 0)


def _runtime(
    code: str,
    *,
    state: dict | None = None,
    pending: list[dict] | None = None,
    gap_limits: dict | None = None,
    params: dict | None = None,
    runtime_account_id: int | None = None,
) -> StrategyRuntime:
    return StrategyRuntime(
        instance_id="si-pending",
        strategy_code=code,
        params=params or {},
        subscriptions=[{"symbol": "rb", "interval": "15m"}],
        mode="SIM",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state=state or {},
        pending=pending or [],
        gap_limits=gap_limits or {},
        runtime_account_id=runtime_account_id,
    )


def _signal(runtime: StrategyRuntime, *, close: str = "3500") -> None:
    runtime.preload({("rb", 15): _history()})
    runtime.start()
    runtime.on_bar(_bar(SIGNAL_TS, close=close, high=str(Decimal(close) + 10), low=str(Decimal(close) - 10)))


def _pending_payload(runtime: StrategyRuntime) -> list[dict]:
    ops = runtime.drain_pending_ops()
    return [dict(op["pending"]) for op in ops if op.get("op") == "create"]


def _transitions(runtime: StrategyRuntime) -> list[dict]:
    return [op for op in runtime.drain_pending_ops() if op.get("op") == "transition"]


def _quote(runtime: StrategyRuntime) -> Decimal | None:
    orders = runtime.drain_orders()
    if not orders:
        return None
    return Decimal(str(orders[0].limit_price)) if orders[0].limit_price is not None else None


class TestWilderAtr14:
    def test_uses_wilder_smoothing_and_ignores_short_history(self) -> None:
        assert _wilder_atr14(_history(14)) is None
        bars = _history(15)
        assert _wilder_atr14(bars) == Decimal("20")
        # 追加一根大波动 bar：ATR = (20*13 + 100)/14
        bars.append(_bar(datetime(2026, 1, 5, 13, 0), high="3550", low="3450", close="3500"))
        expected = (Decimal("20") * Decimal("13") + Decimal("100")) / Decimal("14")
        assert _wilder_atr14(bars) == expected


class TestCreatePending:
    def test_tradable_signal_executes_without_pending(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        runtime.start()
        outcomes = runtime.on_bar(_bar(datetime(2026, 1, 5, 9, 0)))
        # 09:15 可交易：立即走 pipeline，不创建 PENDING。
        assert outcomes[0].status == "EXECUTED"
        assert runtime.pending == {}
        assert runtime.drain_pending_ops() == []
        assert _quote(runtime) is not None

    def test_untradable_final_creates_pending_with_frozen_snapshot(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        assert runtime.drain_orders() == []  # 不下单
        assert len(runtime.pending) == 1
        pending = next(iter(runtime.pending.values()))
        assert pending.signal_ts == SIGNAL_TS
        assert pending.signal_bar_close == Decimal("3500")
        assert pending.atr14_at_signal == Decimal("20")
        assert pending.gap_atr_mult == DEFAULT_GAP_ATR_MULT
        assert pending.gap_pct == DEFAULT_GAP_PCT
        assert pending.intent_hint == "OPEN"
        ops = runtime.drain_pending_ops()
        assert [op["op"] for op in ops] == ["create"]
        assert ops[0]["pending"]["atr14_at_signal"] == "20"

    def test_same_direction_active_pending_is_not_duplicated(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        runtime.drain_pending_ops()
        runtime.state.pop("entered", None)
        # 再喂一根同方向信号（不同 ts、同向同合约）→ 保留最早一条。
        runtime.on_bar(_bar(datetime(2026, 1, 5, 14, 50), close="3501", high="3511", low="3491"))
        assert len(runtime.pending) == 1
        rules = [item["rule"] for item in runtime.drain_observations()]
        assert rules == [RISK_PENDING_MERGED]


class TestExecutePending:
    def test_next_final_executes_at_open_price(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        runtime.drain_pending_ops()
        outcomes = runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert any(item.status == "EXECUTED" for item in outcomes)
        orders = runtime.drain_orders()
        assert len(orders) == 1
        assert Decimal(str(orders[0].limit_price)) == Decimal("3501")  # 首价 = open
        transitions = _transitions(runtime)
        assert transitions[0]["status"] == "EXECUTING"
        assert transitions[0]["first_price"] == "3501"
        assert transitions[0]["gap_mode"] == "ATR"
        assert runtime.pending == {}

    def test_gap_at_threshold_is_allowed(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        runtime.drain_pending_ops()
        # ATR=20；gap 恰好 20 → 等于阈值放行（严格大于才拒绝）。
        runtime.on_bar(_bar(EXEC_TS, open_="3520", high="3530", low="3510", close="3525"))
        assert len(runtime.drain_orders()) == 1
        assert _transitions(runtime)[0]["status"] == "EXECUTING"

    def test_gap_over_atr_is_discarded_without_order(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        runtime.drain_pending_ops()
        outcomes = runtime.on_bar(_bar(EXEC_TS, open_="3521", high="3530", low="3510", close="3525"))
        assert outcomes == []
        assert runtime.drain_orders() == []
        transition = _transitions(runtime)[0]
        assert transition["status"] == "DISCARDED"
        assert transition["risk_rule"] == RISK_PENDING_GAP_EXCEEDED
        assert transition["risk"]["detail"]["gap_mode"] == "ATR"
        assert transition["risk"]["detail"]["first_price"] == "3521"
        assert runtime.pending == {}

    def test_without_atr_uses_pct_fallback(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        runtime.preload({("rb", 15): _history(2)})  # 历史不足 14 个 TR
        runtime.start()
        runtime.on_bar(_bar(SIGNAL_TS, close="3500", high="3510", low="3490"))
        pending = next(iter(runtime.pending.values()))
        assert pending.atr14_at_signal is None
        runtime.drain_pending_ops()

        # 0.5% 内（gap=10/3500≈0.286%）→ 执行
        runtime.on_bar(_bar(EXEC_TS, open_="3510", high="3520", low="3505", close="3515"))
        assert _transitions(runtime)[0]["status"] == "EXECUTING"
        assert _quote(runtime) == Decimal("3510")

    def test_pct_over_limit_is_discarded(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        runtime.preload({("rb", 15): _history(2)})
        runtime.start()
        runtime.on_bar(_bar(SIGNAL_TS, close="3500", high="3510", low="3490"))
        runtime.drain_pending_ops()
        # 0.514% > 0.5% → 拒绝
        runtime.on_bar(_bar(EXEC_TS, open_="3518", high="3520", low="3510", close="3515"))
        assert runtime.drain_orders() == []
        transition = _transitions(runtime)[0]
        assert transition["status"] == "DISCARDED"
        assert transition["gap_mode"] == "PCT"

    def test_close_intent_exempts_gap(self) -> None:
        runtime = _runtime(CLOSE_ONCE_CODE)
        runtime.preload({("rb", 15): _history()})
        runtime.restore_positions(
            [
                {
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "quantity": "1",
                    "avg_price": "3400",
                    "today_quantity": "1",
                    "yesterday_quantity": "0",
                }
            ]
        )
        runtime.start()
        runtime.on_bar(_bar(SIGNAL_TS, close="3500", high="3510", low="3490"))
        pending = next(iter(runtime.pending.values()))
        assert pending.intent_hint == "CLOSE"
        runtime.drain_pending_ops()

        # 跳空 100（> ATR 20）仍应执行平仓（D-82-9 A）。
        runtime.on_bar(_bar(EXEC_TS, open_="3600", high="3610", low="3590", close="3600"))
        orders = runtime.drain_orders()
        assert len(orders) == 1
        assert orders[0].direction is Direction.SHORT
        transitions = _transitions(runtime)
        assert transitions[0]["status"] == "EXECUTING"

    def test_stop_on_wrong_side_is_discarded(self) -> None:
        runtime = _runtime(NOOP_CODE)
        # 手动构造持仓无关；用信号 stop_loss 由策略代码不提供，直接构造 PENDING 注入。
        pending = {
            "pending_id": "pnd-stop-invalid",
            "signal_id": "sig-stop-invalid",
            "signal_reason": "entry",
            "symbol": "rb",
            "contract": "rb2510",
            "interval_minutes": 15,
            "direction": "LONG",
            "signal_ts": SIGNAL_TS.isoformat(),
            "signal_bar_close": "3500",
            "atr14_at_signal": "20",
            "gap_atr_mult": "1",
            "gap_pct": "0.005",
            "stop_loss": "3550",  # 多头止损在首价上方 → 错误一侧
            "take_profit": None,
            "account_id": None,
            "strategy_version_pk": None,
            "status": "PENDING",
        }
        runtime.preload({("rb", 15): _history()})
        runtime.load_pending([pending])
        runtime.start()
        outcomes = runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert outcomes == []
        assert runtime.drain_orders() == []
        transition = _transitions(runtime)[0]
        assert transition["risk_rule"] == RISK_PENDING_STOP_INVALID

    def test_unverifiable_gap_is_discarded(self) -> None:
        runtime = _runtime(NOOP_CODE)
        pending = {
            "pending_id": "pnd-unverifiable",
            "signal_id": "sig-unverifiable",
            "signal_reason": "entry",
            "symbol": "rb",
            "contract": "rb2510",
            "interval_minutes": 15,
            "direction": "LONG",
            "signal_ts": SIGNAL_TS.isoformat(),
            "signal_bar_close": "0",
            "atr14_at_signal": None,
            "gap_atr_mult": "1",
            "gap_pct": "0.005",
            "stop_loss": None,
            "take_profit": None,
            "account_id": None,
            "strategy_version_pk": None,
            "status": "PENDING",
        }
        runtime.preload({("rb", 15): _history()})
        runtime.load_pending([pending])
        runtime.start()
        runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert runtime.drain_orders() == []
        transition = _transitions(runtime)[0]
        assert transition["risk_rule"] == RISK_PENDING_GAP_UNVERIFIABLE
        assert transition["gap_mode"] == "UNVERIFIABLE"

    def test_contract_change_discards_pending(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        runtime.drain_pending_ops()
        # 换月后的执行 bar（新合约）→ 旧 PENDING 作废，不追单。
        runtime.on_bar(
            _bar(
                EXEC_TS,
                open_="3501",
                high="3510",
                low="3495",
                close="3505",
                contract="rb2601",
            )
        )
        assert runtime.drain_orders() == []
        assert _transitions(runtime)[0]["risk_rule"] == "PENDING_CONTRACT_INVALID"


REVERSE_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.state().get("done"):
            return
        if ctx.state().get("side") == "short":
            ctx.open("rb", "SHORT", lots=1, reason="entry")
        else:
            ctx.open("rb", "LONG", lots=1, reason="entry")
        ctx.save_state({**ctx.state(), "done": True})
"""


class TestMultiPending:
    """A1-6c：同向合并保留最早、反向替代、换月独立、过期不执行。"""

    def test_reverse_signal_supersedes_old_pending(self) -> None:
        runtime = _runtime(REVERSE_CODE)
        runtime.preload({("rb", 15): _history()})
        runtime.start()
        runtime.on_bar(_bar(SIGNAL_TS, close="3500", high="3510", low="3490"))
        first = next(iter(runtime.pending.values()))
        assert first.direction is Direction.LONG
        runtime.drain_pending_ops()

        runtime.state.pop("done", None)
        runtime.state["side"] = "short"
        runtime.on_bar(_bar(datetime(2026, 1, 5, 14, 50), close="3501", high="3511", low="3491"))
        # 反向新信号：旧记录 SUPERSEDED，新记录独立插入，活动意图唯一。
        assert len(runtime.pending) == 1
        current = next(iter(runtime.pending.values()))
        assert current.direction is Direction.SHORT
        ops = runtime.drain_pending_ops()
        assert [op["op"] for op in ops] == ["transition", "create"]
        assert ops[0]["pending_id"] == first.pending_id
        assert ops[0]["status"] == "SUPERSEDED"
        assert ops[0]["risk_rule"] == RISK_PENDING_SUPERSEDED
        assert ops[0]["risk"]["detail"]["new_direction"] == "SHORT"

    def test_month_roll_contract_is_not_merged(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        runtime.drain_pending_ops()
        runtime.state.pop("entered", None)
        # 换月后新合约同向信号：唯一约束含 contract → 独立挂起，不合并。
        runtime.on_bar(
            _bar(
                datetime(2026, 1, 5, 14, 50),
                close="3501",
                high="3511",
                low="3491",
                contract="rb2601",
            )
        )
        assert {item.contract for item in runtime.pending.values()} == {
            "rb2510",
            "rb2601",
        }
        ops = runtime.drain_pending_ops()
        assert [op["op"] for op in ops] == ["create"]
        assert ops[0]["pending"]["contract"] == "rb2601"

    def test_expired_pending_is_not_executed(self) -> None:
        runtime = _runtime(NOOP_CODE)
        runtime.preload({("rb", 15): _history()})
        expired = _PendingSignal(
            pending_id="pnd-expired",
            signal_id="sig-expired",
            signal_reason="entry",
            symbol="rb",
            contract="rb2510",
            interval_minutes=15,
            direction=Direction.LONG,
            signal_ts=SIGNAL_TS,
            signal_bar_close=Decimal("3500"),
            atr14_at_signal=Decimal("20"),
            gap_atr_mult=Decimal("1"),
            gap_pct=Decimal("0.005"),
            expires_at=datetime.now() - timedelta(seconds=1),
        )
        runtime.pending[expired.pending_id] = expired
        runtime.start()
        outcomes = runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert outcomes == []
        assert runtime.drain_orders() == []
        assert runtime.pending == {}
        transition = _transitions(runtime)[0]
        assert transition["status"] == "EXPIRED"
        assert transition["risk_rule"] == RISK_PENDING_EXPIRED

    def test_expired_pending_is_not_loaded(self) -> None:
        payload = _account_pending_payload("sig-old", account_id=None)
        payload["expires_at"] = (datetime.now() - timedelta(days=1)).isoformat()
        runtime = _runtime(NOOP_CODE)
        runtime.preload({("rb", 15): _history()})
        runtime.load_pending([payload])
        assert runtime.pending == {}


def _account_pending_payload(signal_id: str, *, account_id: int | None) -> dict:
    return {
        "pending_id": f"pnd-{signal_id}",
        "signal_id": signal_id,
        "signal_reason": "entry",
        "symbol": "rb",
        "contract": "rb2510",
        "interval_minutes": 15,
        "direction": "LONG",
        "signal_ts": SIGNAL_TS.isoformat(),
        "signal_bar_close": "3500",
        "atr14_at_signal": "20",
        "gap_atr_mult": "1",
        "gap_pct": "0.005",
        "stop_loss": None,
        "take_profit": None,
        "account_id": account_id,
        "strategy_version_pk": None,
        "status": "PENDING",
    }


class TestAccountBinding:
    def _pending_for_account(self, account_id: int) -> dict:
        return {
            "pending_id": f"pnd-acct-{account_id}",
            "signal_id": f"sig-acct-{account_id}",
            "signal_reason": "entry",
            "symbol": "rb",
            "contract": "rb2510",
            "interval_minutes": 15,
            "direction": "LONG",
            "signal_ts": SIGNAL_TS.isoformat(),
            "signal_bar_close": "3500",
            "atr14_at_signal": "20",
            "gap_atr_mult": "1",
            "gap_pct": "0.005",
            "stop_loss": None,
            "take_profit": None,
            "account_id": account_id,
            "strategy_version_pk": None,
            "status": "PENDING",
        }

    def test_matching_account_executes(self) -> None:
        runtime = _runtime(NOOP_CODE, runtime_account_id=101)
        runtime.preload({("rb", 15): _history()})
        runtime.load_pending([self._pending_for_account(101)])
        runtime.start()
        runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert len(runtime.drain_orders()) == 1
        assert _transitions(runtime)[0]["status"] == "EXECUTING"

    def test_sim_pending_created_and_executed_same_process(self) -> None:
        """主路径：SIM 绑定账号 101，同进程创建→下一根 final 必须执行成功。"""
        runtime = _runtime(FIRST_ONLY_CODE, runtime_account_id=101)
        runtime.preload({("rb", 15): _history()})
        runtime.start()
        runtime.on_bar(_bar(SIGNAL_TS, close="3500", high="3510", low="3490"))
        pending = next(iter(runtime.pending.values()))
        assert pending.account_id == 101
        create_ops = runtime.drain_pending_ops()
        assert create_ops[0]["op"] == "create"
        assert create_ops[0]["pending"]["account_id"] == 101

        runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert len(runtime.drain_orders()) == 1
        transition = _transitions(runtime)[0]
        assert transition["status"] == "EXECUTING"
        assert "risk" not in transition
        assert runtime.pending == {}

    def test_account_mismatch_fails_closed_with_risk_event(self) -> None:
        """停机换账号后重启：A 账号 PENDING 不得用 B 账号执行。"""
        runtime = _runtime(NOOP_CODE, runtime_account_id=202)
        runtime.preload({("rb", 15): _history()})
        runtime.load_pending([self._pending_for_account(101)])
        runtime.start()
        runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert runtime.drain_orders() == []
        assert runtime.pending == {}
        transition = _transitions(runtime)[0]
        assert transition["status"] == "DISCARDED"
        assert transition["risk_rule"] == RISK_PENDING_ACCOUNT_MISMATCH
        assert transition["risk"]["detail"]["pending_account_id"] == 101
        assert transition["risk"]["detail"]["runtime_account_id"] == 202


class TestRestartAndDuplicate:
    def test_restart_loads_pending_and_executes_once(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        snapshot = _pending_payload(runtime)

        restarted = _runtime(FIRST_ONLY_CODE, state=runtime.export_state(), pending=snapshot)
        restarted.preload({("rb", 15): _history()})
        restarted.start()
        restarted.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert len(restarted.drain_orders()) == 1
        assert _transitions(restarted)[0]["status"] == "EXECUTING"

        # 重复同一 final（水位去重）与下一根新 final（PENDING 已移除）均不得再下单。
        restarted.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        restarted.on_bar(_bar(EXEC_TS + timedelta(minutes=15), open_="3506", high="3515", low="3500", close="3510"))
        assert restarted.drain_orders() == []
        assert restarted.pending == {}

    def test_gap_rejected_pending_does_not_retry(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        _signal(runtime)
        runtime.drain_pending_ops()
        runtime.on_bar(_bar(EXEC_TS, open_="3521", high="3530", low="3510", close="3525"))
        assert runtime.drain_orders() == []
        # 下一根 final 不再执行已作废 PENDING。
        runtime.on_bar(_bar(EXEC_TS + timedelta(minutes=15), open_="3501", high="3510", low="3495", close="3505"))
        assert runtime.drain_orders() == []
        assert runtime.pending == {}


class TestGapThresholdPriority:
    def test_strategy_params_override_instrument_limits(self) -> None:
        runtime = _runtime(
            FIRST_ONLY_CODE,
            params={"pending_gap": {"atr_mult": "0.5", "pct": "0.001"}},
            gap_limits={"rb": {"atr_mult": "9", "pct": "0.5"}},
        )
        assert runtime._gap_thresholds("rb") == (Decimal("0.5"), Decimal("0.001"))

    def test_instrument_limits_fill_missing_values(self) -> None:
        runtime = _runtime(
            FIRST_ONLY_CODE,
            gap_limits={"rb": {"atr_mult": "2", "pct": "0.008"}},
        )
        assert runtime._gap_thresholds("rb") == (Decimal("2"), Decimal("0.008"))

    def test_defaults_when_nothing_configured(self) -> None:
        runtime = _runtime(FIRST_ONLY_CODE)
        assert runtime._gap_thresholds("rb") == (DEFAULT_GAP_ATR_MULT, DEFAULT_GAP_PCT)


@pytest.mark.parametrize(
    ("stop_loss", "direction", "expected"),
    [
        ("3490", Direction.LONG, True),
        ("3510", Direction.LONG, False),
        ("3510", Direction.SHORT, True),
        ("3490", Direction.SHORT, False),
    ],
)
def test_stop_side_validation(stop_loss: str, direction: Direction, expected: bool) -> None:
    runtime = _runtime(FIRST_ONLY_CODE)
    pending = _PendingSignal(
        pending_id="pnd-x",
        signal_id="sig-x",
        signal_reason="entry",
        symbol="rb",
        contract="rb2510",
        interval_minutes=15,
        direction=direction,
        signal_ts=SIGNAL_TS,
        signal_bar_close=Decimal("3500"),
        atr14_at_signal=Decimal("20"),
        gap_atr_mult=Decimal("1"),
        gap_pct=Decimal("0.005"),
        stop_loss=Decimal(stop_loss),
    )
    assert runtime._stop_valid(pending, Decimal("3500")) is expected


class TestReverseBadBar:
    """A1-6c 修复：坏 bar 不得先作废旧 PENDING。"""

    def test_bad_bar_does_not_supersede_reverse_pending(self) -> None:
        runtime = _runtime(REVERSE_CODE)
        runtime.preload({("rb", 15): _history()})
        runtime.start()
        runtime.on_bar(_bar(SIGNAL_TS, close="3500", high="3510", low="3490"))
        original = next(iter(runtime.pending.values()))
        runtime.drain_pending_ops()

        runtime.state.pop("done", None)
        runtime.state["side"] = "short"
        # close=0 的坏 bar：不得作废旧 LONG，也不得创建新 SHORT。
        runtime.on_bar(_bar(datetime(2026, 1, 5, 14, 50), open_="0", high="0", low="0", close="0"))
        assert list(runtime.pending.values()) == [original]
        assert runtime.drain_pending_ops() == []


class TestRejectedPending:
    """A1-6c：pipeline 拒绝/忽略时必须带 risk 事件，便于审计。"""

    def test_pipeline_rejection_transition_carries_risk(self, monkeypatch: pytest.MonkeyPatch) -> None:
        runtime = _runtime(NOOP_CODE)
        runtime.preload({("rb", 15): _history()})
        runtime.load_pending([_account_pending_payload("sig-reject", account_id=None)])
        runtime.start()

        def fake_process(signal, portfolio, bars, **kwargs):  # noqa: ARG001 - 替身需匹配 process 签名
            return SignalOutcome(signal, "REJECTED", "风控拒绝")

        monkeypatch.setattr(runtime.pipeline, "process", fake_process)
        outcomes = runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
        assert [item.status for item in outcomes] == ["REJECTED"]
        transition = _transitions(runtime)[0]
        assert transition["status"] == "REJECTED"
        assert transition["risk_rule"] == RISK_PENDING_REJECTED
        assert transition["risk"]["detail"]["outcome"] == "REJECTED"
        assert transition["risk"]["detail"]["reason"] == "风控拒绝"


def test_pending_partial_close_preserves_close_lots() -> None:
    """B-01：部分平仓进入 PENDING 后，执行时不能退化成全平。"""
    runtime = _runtime(NOOP_CODE)
    runtime.preload({("rb", 15): _history()})
    runtime.restore_positions(
        [
            {
                "symbol": "rb",
                "contract": "rb2510",
                "direction": "LONG",
                "quantity": "3",
                "avg_price": "3450",
                "today_quantity": "3",
                "yesterday_quantity": "0",
            }
        ]
    )
    payload = _account_pending_payload("sig-partial-close", account_id=None)
    payload.update({"direction": "SHORT", "signal_reason": "partial", "close_lots": 2})
    runtime.load_pending([payload])
    runtime.start()
    runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))
    orders = runtime.drain_orders()
    assert len(orders) == 1
    assert orders[0].quantity == Decimal("2")
    assert runtime.instance.positions["rb2510"].quantity == Decimal("3")  # SIM 尚未成交，待回报减仓
