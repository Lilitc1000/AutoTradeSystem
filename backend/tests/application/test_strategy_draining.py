"""W-MA-D：DRAINING 实例的运行期意图门控。

覆盖：
- 不产生新开仓/加仓信号，也不生成新 PENDING；
- 已落库 CLOSE 减仓 PENDING 继续执行（保护/减仓通道不受影响）；
- 残留 OPEN/UNKNOWN PENDING 不执行（DISCARDED + PENDING_DRAINING_OPEN）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.strategy.live.strategy_runtime import (
    RISK_PENDING_DRAINING_OPEN,
    StrategyRuntime,
)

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

NOOP_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        pass
"""

SIGNAL_TS = datetime(2026, 1, 5, 14, 45)
EXEC_TS = datetime(2026, 1, 6, 9, 0)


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
    start = datetime(2026, 1, 5, 9, 0)
    return [
        _bar(start + timedelta(minutes=15 * index))
        for index in range(count)
    ]


def _runtime(
    code: str,
    *,
    draining: bool,
    state: dict | None = None,
    pending: list[dict] | None = None,
    runtime_account_id: int | None = None,
) -> StrategyRuntime:
    return StrategyRuntime(
        instance_id="si-draining",
        strategy_code=code,
        params={},
        subscriptions=[{"symbol": "rb", "interval": "15m"}],
        mode="SIM",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state=state or {},
        pending=pending or [],
        gap_limits={},
        runtime_account_id=runtime_account_id,
        draining=draining,
    )


def _transitions(runtime: StrategyRuntime) -> list[dict]:
    return [op for op in runtime.drain_pending_ops() if op.get("op") == "transition"]


def _pending_payload(
    *, intent_hint: str, pending_id: str = "pnd-drain", direction: str = "LONG"
) -> dict:
    return {
        "pending_id": pending_id,
        "signal_id": pending_id,
        "signal_reason": "entry",
        "symbol": "rb",
        "contract": "rb2510",
        "interval_minutes": 15,
        "direction": direction,
        "intent_hint": intent_hint,
        "signal_ts": SIGNAL_TS.isoformat(),
        "signal_bar_close": "3500",
        "atr14_at_signal": "20",
        "gap_atr_mult": "1",
        "gap_pct": "0.005",
        "stop_loss": "3450",
        "take_profit": None,
        "account_id": None,
        "strategy_version_pk": None,
        "status": "PENDING",
    }


def test_draining_ignores_new_open_and_does_not_park() -> None:
    runtime = _runtime(FIRST_ONLY_CODE, draining=True)
    runtime.preload({("rb", 15): _history()})
    runtime.start()

    outcomes = runtime.on_bar(_bar(SIGNAL_TS))

    assert [item.status for item in outcomes] == ["IGNORED"]
    assert outcomes[0].reason == "DRAINING_NO_NEW_OPEN"
    assert runtime.pending == {}
    assert runtime.drain_pending_ops() == []
    assert runtime.drain_orders() == []


def test_draining_executes_close_pending() -> None:
    runtime = _runtime(CLOSE_ONCE_CODE, draining=True)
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

    runtime.on_bar(_bar(SIGNAL_TS))
    pending = next(iter(runtime.pending.values()))
    assert pending.intent_hint == "CLOSE"
    runtime.drain_pending_ops()

    runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))

    orders = runtime.drain_orders()
    assert len(orders) == 1
    assert orders[0].direction is Direction.SHORT
    assert _transitions(runtime)[0]["status"] == "EXECUTING"


def test_draining_discards_residual_open_pending() -> None:
    runtime = _runtime(
        NOOP_CODE,
        draining=True,
        pending=[_pending_payload(intent_hint="OPEN")],
    )
    runtime.preload({("rb", 15): _history()})
    runtime.start()

    outcomes = runtime.on_bar(
        _bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505")
    )

    assert outcomes == []
    assert runtime.drain_orders() == []
    transition = _transitions(runtime)[0]
    assert transition["status"] == "DISCARDED"
    assert transition["risk_rule"] == RISK_PENDING_DRAINING_OPEN
    assert transition["risk"]["detail"]["intent_hint"] == "OPEN"


def test_non_draining_runtime_still_creates_pending() -> None:
    """对照：非 DRAINING 时同样的不可交易信号仍应 park 成 PENDING。"""
    runtime = _runtime(FIRST_ONLY_CODE, draining=False)
    runtime.preload({("rb", 15): _history()})
    runtime.start()

    runtime.on_bar(_bar(SIGNAL_TS))

    assert len(runtime.pending) == 1
    assert next(iter(runtime.pending.values())).intent_hint == "OPEN"


def test_draining_executes_lowercase_close_pending() -> None:
    """历史 data 可能写 close/Close：归一后仍按减仓执行。"""
    runtime = _runtime(
        NOOP_CODE,
        draining=True,
        pending=[
            _pending_payload(
                intent_hint="close", pending_id="pnd-lower-close", direction="SHORT"
            )
        ],
    )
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

    runtime.on_bar(_bar(EXEC_TS, open_="3501", high="3510", low="3495", close="3505"))

    orders = runtime.drain_orders()
    assert len(orders) == 1
    assert orders[0].direction is Direction.SHORT
