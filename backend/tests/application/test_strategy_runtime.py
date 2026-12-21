"""StrategyRuntime：用户策略意图、恢复模式、合约匹配。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction, Offset
from futures_trading.common.types import Money
from futures_trading.trading.application import strategy as strategy_service
from futures_trading.trading.application.execution.projections import trading_day_start
from futures_trading.trading.application.strategy.live.strategy_runtime import (
    WATERMARK_STATE_KEY,
    StrategyRuntime,
)
from futures_trading.trading.application.strategy.live.strategy_runtime_types import (
    RISK_BAR_FINAL_CONFLICT,
    RISK_BAR_MISSING_FINAL,
    RISK_BAR_PROVISIONAL_FINAL,
)
from futures_trading.trading.infrastructure.persistence import models
from tests.support.cost import legacy_cost_model
from tests.support.strategy_db import patch_strategy_service_db
from tests.support.trades import seed_filled_order

BUY_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.open("rb", "LONG", lots=1, reason="entry")
"""

CLOSE_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.position("rb") is not None:
            ctx.close("rb", reason="exit")
"""


def _bar_at(ts: datetime, close: str = "3500", contract: str = "rb2510") -> Bar:
    price = Decimal(close)
    return Bar(
        symbol="rb",
        interval_minutes=15,
        ts=ts,
        open=price,
        high=price + Decimal("10"),
        low=price - Decimal("10"),
        close=price,
        volume=Decimal("100"),
        contract=contract,
    )


def _bar(close: str = "3500", contract: str = "rb2510") -> Bar:
    return _bar_at(datetime(2026, 1, 5, 9, tzinfo=UTC), close, contract)


def _runtime(
    code: str,
    mode: str = "BACKTEST",
    *,
    state: dict | None = None,
    recovering: bool = False,
) -> StrategyRuntime:
    return StrategyRuntime(
        instance_id="si-test",
        strategy_code=code,
        params={},
        subscriptions=[{"symbol": "rb", "interval": "15m"}],
        mode=mode,
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state=state or {},
        recovering=recovering,
        cost_model=legacy_cost_model() if mode.upper() == "BACKTEST" else None,
    )


class TestBacktestRuntime:
    def test_buy_creates_position(self) -> None:
        runtime = _runtime(BUY_CODE)
        runtime.preload({("rb", 15): [_bar()]})
        runtime.start()
        outcomes = runtime.on_bar(_bar("3510"))
        assert outcomes
        assert outcomes[0].status == "EXECUTED"
        assert runtime.position("rb") is not None
        assert runtime.broker is not None

    def test_wrong_interval_ignored(self) -> None:
        runtime = _runtime(BUY_CODE)
        bar = _bar()
        object.__setattr__(bar, "interval_minutes", 5)  # frozen dataclass，测试专用
        assert runtime.on_bar(bar) == []


class TestDayRoll:
    def test_live_bar_before_21_does_not_reset(self) -> None:
        """运行期日切与 DB 日切同一 21:00 判定——20:59 不清零。"""
        runtime = _runtime(BUY_CODE, mode="SIM")
        runtime.preload({("rb", 15): [_bar()]})
        runtime.instance.daily_pnl = Money(Decimal("100"))
        runtime._trading_day = trading_day_start(datetime(2026, 1, 4, 13, tzinfo=UTC))
        runtime.on_bar(_bar_at(datetime(2026, 1, 5, 12, 59, tzinfo=UTC)))
        assert runtime.instance.daily_pnl == Money(Decimal("100"))
        # 21:00 CST（13:00 UTC）才进入下一交易日并清零
        runtime.on_bar(_bar_at(datetime(2026, 1, 5, 13, 0, tzinfo=UTC)))
        assert runtime.instance.daily_pnl == Money(Decimal("0"))

    def test_live_bar_crossing_21_resets_today_and_daily_pnl(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        runtime.preload({("rb", 15): [_bar()]})
        runtime.restore_positions(
            [
                {
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "quantity": "1",
                    "avg_price": "3450",
                    "today_quantity": "1",
                    "yesterday_quantity": "0",
                }
            ]
        )
        runtime.instance.daily_pnl = Money(Decimal("100"))
        runtime._trading_day = trading_day_start(datetime(2026, 1, 4, 13, tzinfo=UTC))
        bar = Bar(
            symbol="rb",
            interval_minutes=15,
            ts=datetime(2026, 1, 5, 13, tzinfo=UTC),
            open=Decimal("3500"),
            high=Decimal("3510"),
            low=Decimal("3490"),
            close=Decimal("3500"),
            volume=Decimal("100"),
            contract="rb2510",
        )
        runtime.on_bar(bar)
        position = runtime.instance.positions["rb2510"]
        assert position.today_quantity == Decimal("0")
        assert runtime.instance.daily_pnl == Money(Decimal("0"))


class TestRecovery:
    def test_restore_and_close_in_recovery(self) -> None:
        runtime = _runtime(CLOSE_CODE, mode="SIM")
        runtime.preload({("rb", 15): [_bar()]})
        runtime.restore_positions(
            [
                {
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "quantity": "1",
                    "avg_price": "3450",
                    "today_quantity": "1",
                    "yesterday_quantity": "0",
                }
            ]
        )
        assert runtime.position("rb") is not None
        outcomes = runtime.recover()
        assert outcomes
        assert outcomes[0].status == "EXECUTED"
        commands = runtime.drain_orders()
        assert len(commands) == 1
        assert commands[0].contract == "rb2510"
        assert commands[0].direction is Direction.SHORT
        assert commands[0].offset in {Offset.CLOSE, Offset.CLOSE_TODAY, Offset.CLOSE_YESTERDAY}

    def test_recovering_suppresses_new_entry(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        runtime.preload({("rb", 15): [_bar()]})
        outcomes = runtime.recover()
        assert outcomes == []
        assert runtime.drain_orders() == []

    def test_recover_does_not_replay_already_decided_bar(self) -> None:
        """F-82：重启 recover 不得对水位内的最后一根 bar 再次调用策略。"""
        runtime = _runtime(CLOSE_CODE, mode="SIM")
        runtime.preload({("rb", 15): [_bar()]})
        runtime.restore_positions(
            [
                {
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "quantity": "1",
                    "avg_price": "3450",
                    "today_quantity": "1",
                    "yesterday_quantity": "0",
                }
            ]
        )
        runtime.final_watermarks[("rb", 15)] = _bar().ts
        assert runtime.recover() == []
        assert runtime.drain_orders() == []


class TestFinalDecisionDedup:
    """F-82 A1-3：forming 不决策，final 按 ts 水位至多决策一次。"""

    def test_forming_updates_cache_but_does_not_decide(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        runtime.start()
        base = _bar()
        assert runtime.on_bar(replace(base, final=False, close=Decimal("3501"))) == []
        assert runtime.on_bar(replace(base, final=False, close=Decimal("3502"))) == []
        assert runtime.drain_orders() == []

        outcomes = runtime.on_bar(replace(base, final=True, close=Decimal("3503")))
        assert len(outcomes) == 1
        assert len(runtime.drain_orders()) == 1

    def test_duplicate_final_decides_once_and_restart_keeps_watermark(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        final = _bar()
        runtime.on_bar(final)
        assert runtime.on_bar(final) == []
        assert len(runtime.drain_orders()) == 1

        # 模拟进程/容器重启：水位随 state 持久化后不得重放同一 final ts。
        restarted = _runtime(BUY_CODE, mode="SIM", state=runtime.export_state())
        assert restarted.on_bar(final) == []
        assert restarted.drain_orders() == []

    def test_final_conflict_keeps_first_decision_and_observes(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        final = _bar("3500")
        runtime.on_bar(final)
        assert len(runtime.drain_orders()) == 1

        changed = replace(final, close=Decimal("3520"), high=Decimal("3530"))
        assert runtime.on_bar(changed) == []
        assert runtime.drain_orders() == []
        observations = runtime.drain_observations()
        assert [item["rule"] for item in observations] == [RISK_BAR_FINAL_CONFLICT]

    def test_missing_final_is_non_terminal_and_observed_once(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        missing = replace(_bar(), final=None)
        assert runtime.on_bar(missing) == []
        assert runtime.on_bar(missing) == []
        assert runtime.drain_orders() == []
        observations = runtime.drain_observations()
        assert [item["rule"] for item in observations] == [RISK_BAR_MISSING_FINAL]

    def test_export_state_keeps_watermarks_out_of_user_state(self) -> None:
        runtime = _runtime(BUY_CODE)
        runtime.save_state({"k": 1})
        runtime.final_watermarks[("rb", 15)] = _bar().ts
        state = runtime.export_state()
        assert state["k"] == 1
        assert WATERMARK_STATE_KEY in state
        assert WATERMARK_STATE_KEY not in runtime.state


# ---- 新 P1：策略侧 trade.fill 按 trade_id 幂等 ----


class _LiveFill:
    """trade.fill payload 还原的轻量成交（SIM/LIVE 复用）。"""

    def __init__(
        self,
        trade_id: str,
        *,
        direction: Direction = Direction.LONG,
        offset: Offset = Offset.OPEN,
        quantity: str = "1",
        price: str = "3500",
    ) -> None:
        self.trade_id = trade_id
        self.contract = "rb2510"
        self.symbol = "rb"
        self.direction = direction
        self.offset = offset
        self.filled_quantity = int(Decimal(quantity))
        self.avg_fill_price = Decimal(price)
        self.status = "FILLED"


def test_duplicate_live_fill_does_not_double_position() -> None:
    runtime = _runtime(BUY_CODE, mode="SIM")
    fill = _LiveFill("T-open-1")
    runtime.apply_fill(fill)
    runtime.apply_fill(fill)  # 重复发布/重连重发
    position = runtime.instance.positions["rb2510"]
    assert position.quantity == 1
    assert runtime.instance.positions["rb2510"].quantity == Decimal("1")


def test_close_today_fill_reduces_today_quantity() -> None:
    """成交 offset=CLOSE_TODAY 时策略持仓必须扣今仓（不能只扣总量）。"""
    runtime = _runtime(CLOSE_CODE, mode="SIM")
    runtime.restore_positions(
        [
            {
                "symbol": "rb",
                "contract": "rb2510",
                "direction": "LONG",
                "quantity": "2",
                "avg_price": "3400",
                "today_quantity": "2",
                "yesterday_quantity": "0",
            }
        ]
    )
    runtime.apply_fill(
        _LiveFill(
            "T-close-today-1",
            direction=Direction.SHORT,
            offset=Offset.CLOSE_TODAY,
            quantity="1",
            price="3500",
        )
    )
    position = runtime.instance.positions["rb2510"]
    assert position.quantity == Decimal("1")
    assert position.today_quantity == Decimal("1")
    assert position.yesterday_quantity == Decimal("0")


def test_duplicate_live_close_fill_does_not_double_daily_pnl() -> None:
    runtime = _runtime(CLOSE_CODE, mode="SIM")
    runtime.restore_positions(
        [
            {
                "symbol": "rb",
                "contract": "rb2510",
                "direction": "LONG",
                "quantity": "2",
                "avg_price": "3400",
                "today_quantity": "2",
                "yesterday_quantity": "0",
            }
        ]
    )
    fill = _LiveFill(
        "T-close-1",
        direction=Direction.SHORT,
        offset=Offset.CLOSE,
        quantity="1",
        price="3500",
    )
    runtime.apply_fill(fill)
    pnl_after_first = runtime.instance.daily_pnl
    runtime.apply_fill(fill)  # 同一 trade_id 重复
    assert runtime.instance.positions["rb2510"].quantity == 1
    assert runtime.instance.daily_pnl == pnl_after_first
    # 新 trade_id 正常计入
    runtime.apply_fill(
        _LiveFill(
            "T-close-2",
            direction=Direction.SHORT,
            offset=Offset.CLOSE,
            quantity="1",
            price="3500",
        )
    )
    assert "rb2510" not in runtime.instance.positions
    assert runtime.instance.daily_pnl > pnl_after_first


@pytest.mark.asyncio
async def test_load_runtime_payload_filters_positions_by_account(db, monkeypatch: pytest.MonkeyPatch) -> None:
    """恢复载荷带 account_id 时只返回该账号的持仓。"""
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id="stg-restore",
            name="restore",
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            models.StrategyInstance(
                instance_id="si-restore",
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                status="RUNNING",
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
            )
        )
        for account_id, quantity in ((101, "2"), (102, "5")):
            if await session.get(models.TradeAccount, account_id) is None:
                session.add(
                    models.TradeAccount(
                        id=account_id,
                        name=f"acct-{account_id}",
                        broker_id="9999",
                        user_id=f"u-{account_id}",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front=f"tcp://td-{account_id}",
                    )
                )
                await session.flush()
            await seed_filled_order(
                session,
                account_id=account_id,
                instance_id="si-restore",
                order_id=f"o-restore-{account_id}",
                idempotency_key=f"k-restore-{account_id}",
                trade_id=f"T-restore-{account_id}",
                ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
                quantity=quantity,
            )
    patch_strategy_service_db(monkeypatch, db)
    payload_a = await strategy_service.load_runtime_payload("si-restore", account_id=101)
    assert payload_a is not None
    assert [(p["contract"], Decimal(p["quantity"])) for p in payload_a["positions"]] == [("rb2701", Decimal("2"))]
    payload_b = await strategy_service.load_runtime_payload("si-restore", account_id=102)
    assert payload_b is not None
    assert [(p["contract"], Decimal(p["quantity"])) for p in payload_b["positions"]] == [("rb2701", Decimal("5"))]


class TestProvisionalFinal:
    """2026-11-16 review：tick 兜底 provisional final 不得驱动策略决策。"""

    def test_provisional_final_is_ignored_until_tq_final_arrives(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        provisional = replace(_bar(), final=True, provisional=True)
        assert runtime.on_bar(provisional) == []
        assert runtime.drain_orders() == []
        # 不写历史、不推进决策水位（否则 TQ 同 ts final 会被当成重复）
        assert runtime.bars[("rb", 15)] == []
        assert ("rb", 15) not in runtime.final_watermarks
        observations = runtime.drain_observations()
        assert [item["rule"] for item in observations] == [RISK_BAR_PROVISIONAL_FINAL]

        # TQ final 同 ts 到达：正常决策一次
        tq_final = replace(_bar(), final=True)
        assert len(runtime.on_bar(tq_final)) == 1
        assert len(runtime.drain_orders()) == 1
        assert runtime.bars[("rb", 15)][-1].provisional is False

    def test_provisional_observation_is_deduplicated(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        bar = replace(_bar(), final=True, provisional=True)
        runtime.on_bar(bar)
        runtime.on_bar(bar)
        assert [item["rule"] for item in runtime.drain_observations()] == [RISK_BAR_PROVISIONAL_FINAL]


PARTIAL_CLOSE_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class PartialCloseDemo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        position = ctx.position("rb")
        if position is None:
            ctx.open("rb", "LONG", lots=3, stop_loss=3400, take_profit=3600, reason="entry")
        elif position.quantity > 1:
            ctx.close("rb", lots=2, reason="partial")
        else:
            ctx.close("rb", reason="exit")
"""

OVERCLOSE_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class OvercloseDemo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.open("rb", "LONG", lots=3, stop_loss=3400, take_profit=3600, reason="entry")
        else:
            ctx.close("rb", lots=5, reason="too much")
"""


def test_partial_close_reduces_position_and_shrinks_local_protections() -> None:
    """B-01：回测 ctx.close(lots=2) 只平 2 手，剩余仓位与本地保护单同步缩量。"""
    runtime = _runtime(PARTIAL_CLOSE_CODE)
    runtime.preload({("rb", 15): [_bar("3500")]})
    runtime.start()
    first = runtime.on_bar(_bar("3510"))
    assert first[0].status == "EXECUTED"
    assert runtime.position("rb").quantity == Decimal("3")
    assert sorted(p.quantity for p in runtime._protections) == [Decimal("3"), Decimal("3")]

    runtime.drain_orders()
    second = runtime.on_bar(_bar_at(datetime(2026, 1, 5, 9, 15, tzinfo=UTC), "3520"))
    assert second[0].status == "EXECUTED"
    assert second[0].lots == 2
    assert runtime.position("rb").quantity == Decimal("1")
    assert sorted(p.quantity for p in runtime._protections) == [Decimal("1"), Decimal("1")]

    assert runtime.broker is not None
    closes = [order for order in runtime.broker.orders.values() if order.offset is not Offset.OPEN]
    assert len(closes) == 1
    assert closes[0].quantity == Decimal("2")
    assert closes[0].offset is Offset.CLOSE_TODAY  # rb 为 SHFE；今日开仓先平今
    assert closes[0].direction is Direction.SHORT


def test_partial_close_more_than_position_is_rejected_without_order() -> None:
    """B-01：部分平仓手数超过可平量 fail-closed，不静默截断/全平。"""
    runtime = _runtime(OVERCLOSE_CODE)
    runtime.preload({("rb", 15): [_bar("3500")]})
    runtime.start()
    first = runtime.on_bar(_bar("3510"))
    assert first[0].status == "EXECUTED"
    assert runtime.position("rb").quantity == Decimal("3")
    runtime.drain_orders()

    second = runtime.on_bar(_bar_at(datetime(2026, 1, 5, 9, 15, tzinfo=UTC), "3520"))
    assert second and second[0].status == "REJECTED"
    assert "超过可平" in (second[0].reason or "")
    assert runtime.position("rb").quantity == Decimal("3")
    assert runtime.broker is not None
    assert [o for o in runtime.broker.orders.values() if o.offset is not Offset.OPEN] == []
    assert sorted(p.quantity for p in runtime._protections) == [Decimal("3"), Decimal("3")]


RESTING_LIMIT_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class RestingLimitDemo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        state = ctx.state()
        if not state.get("placed"):
            cid = ctx.open_limit(
                "rb", "LONG", price=3490, lots=1, stop_loss=3400, take_profit=3600,
                ttl_bars=2, client_order_id="L-1", reason="left-entry",
            )
            ctx.save_state({**state, "placed": cid})
"""

RESTING_TTL1_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class RestingTtl1Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        state = ctx.state()
        if not state.get("placed"):
            ctx.open_limit("rb", "LONG", price=3400, lots=1, stop_loss=3300, ttl_bars=1, client_order_id="TTL-1")
            ctx.save_state({**state, "placed": True})
"""

RESTING_CANCEL_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class RestingCancelDemo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        state = ctx.state()
        if not state.get("placed"):
            ctx.open_limit("rb", "LONG", price=3400, lots=1, stop_loss=3300, ttl_bars=5, client_order_id="C-1")
            ctx.save_state({**state, "placed": True})
        elif not state.get("cancelled"):
            ctx.cancel_order("C-1")
            ctx.save_state({**state, "cancelled": True})
"""


def _next_bar(close: str = "3500") -> Bar:
    return _bar_at(datetime(2026, 1, 5, 9, 15, tzinfo=UTC), close)


def test_resting_limit_is_not_filled_on_signal_bar_and_fills_next_bar() -> None:
    """B-02 P1：限价单在信号 bar 只入队/提交，绝不本 bar 成交；下一 bar 才可撮合。"""
    runtime = _runtime(RESTING_LIMIT_CODE)
    runtime.preload({("rb", 15): [_bar("3500")]})
    runtime.start()

    first = runtime.on_bar(_bar("3500"))
    assert first and first[0].status == "EXECUTED"
    assert runtime.position("rb") is None  # 信号 bar 未成交
    assert runtime.broker is not None
    orders = list(runtime.broker.orders.values())
    assert len(orders) == 1 and orders[0].offset is Offset.OPEN
    assert orders[0].limit_price == Decimal("3490")

    runtime.on_bar(_next_bar("3500"))
    assert runtime.position("rb") is not None
    assert runtime.position("rb").quantity == Decimal("1")
    assert runtime.broker.orders[orders[0].order_id].status.value == "FILLED"
    # 成交后本地保护单按成交数量 1 创建
    assert sorted(protection.quantity for protection in runtime._protections) == [Decimal("1"), Decimal("1")]
    # TTL 已在成交后结束：不应再残留 resting 条目
    assert runtime._resting_entries == []


def test_resting_limit_ttl_expires_without_position_or_fees() -> None:
    """B-02 P1：ttl_bars=1 的未触价挂单在下一执行 bar 后撤销，无仓位/无成交。"""
    runtime = _runtime(RESTING_TTL1_CODE)
    runtime.preload({("rb", 15): [_bar("3500")]})
    runtime.start()
    runtime.on_bar(_bar("3500"))
    assert runtime.broker is not None
    order = next(iter(runtime.broker.orders.values()))
    assert order.status.value == "SUBMITTED"

    runtime.on_bar(_next_bar("3500"))
    assert runtime.position("rb") is None
    assert order.status.value == "CANCELLED"
    assert runtime.broker.filled_orders() == []
    assert runtime._resting_entries == []


def test_resting_limit_cancel_order_cancels_submitted_order() -> None:
    """B-02 P1：ctx.cancel_order(client_order_id) 撤销未成交限价单。"""
    runtime = _runtime(RESTING_CANCEL_CODE)
    runtime.preload({("rb", 15): [_bar("3500")]})
    runtime.start()
    runtime.on_bar(_bar("3500"))
    assert runtime.broker is not None
    order = next(iter(runtime.broker.orders.values()))
    assert order.status.value == "SUBMITTED"

    runtime.on_bar(_next_bar("3500"))  # 先撤单，broker 本 bar 不应再成交
    assert order.status.value == "CANCELLED"
    assert runtime.position("rb") is None
    assert runtime._resting_entries == []


def test_resting_limit_multi_period_signal_then_execution_bar() -> None:
    """B-02 P1：多周期 on_signal_bar 挂单，下一执行 bar 才成交（不本 bar 成交）。"""
    runtime = _runtime(RESTING_LIMIT_CODE)
    runtime.preload({("rb", 15): [_bar("3500")]})
    runtime.start()
    first = runtime.on_signal_bar(_bar("3500"))
    assert first and first[0].status == "EXECUTED"
    assert runtime.position("rb") is None
    assert runtime.broker is not None
    runtime.on_execution_bar(_next_bar("3500"))
    assert runtime.position("rb") is not None
    assert runtime.position("rb").quantity == Decimal("1")


def test_resting_limit_is_cancelled_before_roll_old_contract_bar() -> None:
    """B-02 P1：换月前撤销旧合约 resting 挂单，避免旧单被新合约 bar 误撮合。"""
    from futures_trading.trading.application.roll import RollEvent

    runtime = _runtime(RESTING_LIMIT_CODE)
    runtime.preload({("rb", 15): [_bar("3500")]})
    runtime.start()
    runtime.on_bar(_bar("3500"))
    assert runtime.broker is not None
    order = next(iter(runtime.broker.orders.values()))
    assert order.status.value == "SUBMITTED"
    event = RollEvent(
        symbol="rb",
        ts=datetime(2026, 1, 5, 9, 5, tzinfo=UTC),
        old_contract="rb2510",
        new_contract="rb2601",
        old_price=Decimal("3500"),
        new_price=Decimal("3500"),
    )
    runtime.roll_position(event)
    assert order.status.value == "CANCELLED"
    assert runtime._resting_entries == []
    assert runtime.position("rb") is None


RESTING_VIEW_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class RestingViewDemo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        state = ctx.state()
        if not state.get("placed"):
            ctx.open_limit(
                "rb", "LONG", price=3490, lots=1, stop_loss=3400,
                ttl_bars=2, client_order_id="V-1", reason="view",
            )
            ctx.save_state({**state, "placed": True})
        elif "snap" not in state:
            ctx.save_state(
                {
                    **state,
                    "snap": [
                        (o.client_order_id, o.status, str(o.limit_price), o.ttl_bars, bool(o.order_id))
                        for o in ctx.orders("rb")
                    ],
                }
            )
"""


def test_resting_limit_orders_view_and_lifecycle_stats() -> None:
    """B-02 P1：ctx.orders 可见 resting 挂单；生命周期计数随成交更新。"""
    runtime = _runtime(RESTING_VIEW_CODE)
    runtime.preload({("rb", 15): [_bar("3500")]})
    runtime.start()
    runtime.on_bar(_bar("3500"))
    views = runtime.resting_order_views()
    assert len(views) == 1
    view = views[0]
    assert view.client_order_id == "V-1"
    assert view.status == "RESTING"
    assert view.limit_price == Decimal("3490")
    assert view.ttl_bars == 2
    assert view.order_id
    assert runtime.resting_stats == {
        "queued": 1,
        "submitted": 1,
        "filled": 0,
        "expired": 0,
        "cancelled": 0,
        "cancelled_by_roll": 0,
        "rejected": 0,
        "active_at_end": 1,
    }

    runtime.on_bar(_next_bar("3500"))
    assert runtime.state["snap"] == [("V-1", "RESTING", "3490", 2, True)]
    stats = runtime.resting_stats
    assert stats["filled"] == 1 and stats["active_at_end"] == 0
    assert runtime.resting_order_views() == []
