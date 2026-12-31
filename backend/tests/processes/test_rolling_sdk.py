"""Batch B 验收 W-RU-08：自动跟踪 CODE 的 SDK 元数据/名单语义（回测/SDK）。

- auto 回测中 ``ctx.membership()/instrument()/instruments()`` 按当根 bar 所属交易日
  的 ``UniverseGate`` 状态；static 计划保持旧行为（active=订阅集合/无 exit-only）；
- 旧式硬编码品种的 CODE 不会被自动迁移去交易新成员（仍只交易 rb），但父进程门禁
  在移出后拒绝其 OPEN（exit-only），绝不放行新开；
- 新代码通过 SDK 名单/元数据可交易新纳入成员并在移出后仅平仓。
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.roll import RollBook
from futures_trading.trading.application.strategy.backtest.rolling_backtest import run_rolling_backtest_job
from futures_trading.trading.application.strategy.live.strategy_runtime import StrategyRuntime
from futures_trading.trading.application.strategy.universe import resolve_universe
from futures_trading.trading.domain.universe import GateState, UniverseGate
from tests.support.cost import legacy_cost_model
from tests.support.rolling import (
    CODE_HARDCODED_RB,
    CODE_MEMBERSHIP,
    MinuteFeeder,
    day_bars_loader,
    make_code_spec,
    synthetic_timeline,
)

PROBE_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class Probe(Strategy):
    def on_start(self, ctx: CodeContext) -> None:
        self.record(ctx, None, "start")

    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        self.record(ctx, bar, bar.symbol + "@" + bar.ts.isoformat())

    def record(self, ctx: CodeContext, bar, tag: str) -> None:
        m = ctx.membership()
        state = dict(ctx.state())
        rows = list(state.get("rows") or [])
        rb = ctx.instrument("rb")
        hc = ctx.instrument("hc")
        zn = ctx.instrument("zn")
        cu = ctx.instrument("cu")
        rows.append({
            "tag": tag,
            "active": sorted(m.active),
            "exit_only": sorted(m.exit_only),
            "staged": sorted(m.staged),
            "entry_blocked": bool(m.entry_blocked),
            "effective": m.effective_trading_day.isoformat() if m.effective_trading_day else None,
            "instruments": sorted(ctx.instruments().keys()),
            "rb_mult": str(rb.multiplier) if rb is not None else None,
            "rb_tick": str(rb.tick_size) if rb is not None else None,
            "rb_exchange": rb.exchange if rb is not None else None,
            "hc_mult": str(hc.multiplier) if hc is not None else None,
            "zn_not_none": zn is not None,
            "cu_is_none": cu is None,
        })
        ctx.save_state({**state, "rows": rows})
"""


def _sdk_bar(symbol: str, ts: datetime, *, minutes: int = 15) -> Bar:
    price = Decimal("1000")
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=Price(price),
        high=Price(price + Decimal("5")),
        low=Price(price - Decimal("5")),
        close=Price(price),
        volume=Quantity(Decimal("1000")),
    )


def _probe_runtime(gate: UniverseGate | None, subscriptions: tuple[str, ...] = ("rb", "hc", "zn")) -> StrategyRuntime:
    return StrategyRuntime(
        instance_id="si-sdk-probe",
        strategy_code=PROBE_CODE,
        params={},
        subscriptions=[{"symbol": symbol, "interval": "15m"} for symbol in subscriptions],
        mode="BACKTEST",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state={},
        cost_model=legacy_cost_model(symbols=subscriptions),
        universe_gate=gate,
    )


class TestSdkMembershipInAutoBacktest:
    def test_membership_and_instruments_reflect_gate_per_bar(self) -> None:
        day1 = date(2025, 12, 8)
        day2 = date(2025, 12, 9)
        gate = UniverseGate(
            {
                day1: GateState(
                    active=frozenset({"rb"}),
                    exit_only=frozenset({"hc"}),
                    staged=frozenset({"zn"}),
                    entry_blocked=False,
                    effective_trading_day=day1,
                ),
                day2: GateState(
                    active=frozenset({"rb"}),
                    exit_only=frozenset({"hc"}),
                    staged=frozenset(),
                    entry_blocked=True,
                    effective_trading_day=day2,
                ),
            }
        )
        runtime = _probe_runtime(gate)
        runtime.start()
        # 当根 bar 所属交易日（含夜盘归属）决定成员/元数据；staged 只读展示但不等于 active。
        runtime.on_bar(_sdk_bar("rb", datetime.combine(day1, time(9, 0))))
        runtime.on_bar(_sdk_bar("hc", datetime.combine(day1, time(9, 0))))
        runtime.on_bar(_sdk_bar("zn", datetime.combine(day1, time(9, 0))))
        runtime.on_bar(_sdk_bar("rb", datetime.combine(day2, time(9, 0))))
        rows = runtime.state["rows"]
        start = rows[0]
        assert start["tag"] == "start"
        assert start["active"] == ["rb"] and start["exit_only"] == ["hc"] and start["staged"] == ["zn"]
        assert start["entry_blocked"] is False and start["effective"] == "2025-12-08"
        assert start["instruments"] == ["hc", "rb", "zn"]
        assert start["rb_mult"] == "10" and start["rb_exchange"] == "SHFE"
        assert start["hc_mult"] == "10" and start["zn_not_none"] is True and start["cu_is_none"] is True

        by_tag = {row["tag"]: row for row in rows[1:]}
        for tag in ("rb@2025-12-08T09:00:00", "hc@2025-12-08T09:00:00", "zn@2025-12-08T09:00:00"):
            row = by_tag[tag]
            assert row["active"] == ["rb"]
            assert row["exit_only"] == ["hc"]
            assert row["staged"] == ["zn"]
            assert row["instruments"] == ["hc", "rb", "zn"]
            assert row["entry_blocked"] is False
        blocked = by_tag["rb@2025-12-09T09:00:00"]
        assert blocked["active"] == ["rb"] and blocked["exit_only"] == ["hc"]
        assert blocked["staged"] == [] and blocked["entry_blocked"] is True
        # staged=∅ 后 zn 不再出现在订阅/membership/instruments；未纳入的 cu 永远 None
        assert blocked["instruments"] == ["hc", "rb"]
        assert blocked["zn_not_none"] is False and blocked["cu_is_none"] is True

    def test_staged_symbol_exposed_only_while_staged(self) -> None:
        day1 = date(2025, 12, 8)
        day2 = date(2025, 12, 9)
        gate = UniverseGate(
            {
                day1: GateState(
                    active=frozenset({"rb"}),
                    staged=frozenset({"zn"}),
                    effective_trading_day=day1,
                ),
                day2: GateState(active=frozenset({"rb", "zn"}), effective_trading_day=day2),
            }
        )
        runtime = _probe_runtime(gate)
        runtime.start()
        runtime.on_bar(_sdk_bar("zn", datetime.combine(day1, time(9, 0))))
        runtime.on_bar(_sdk_bar("zn", datetime.combine(day2, time(9, 0))))
        rows = {row["tag"]: row for row in runtime.state["rows"]}
        staged_row = rows["zn@2025-12-08T09:00:00"]
        assert staged_row["staged"] == ["zn"] and staged_row["active"] == ["rb"]
        assert "zn" in staged_row["instruments"] and staged_row["zn_not_none"] is True
        active_row = rows["zn@2025-12-09T09:00:00"]
        assert active_row["active"] == ["rb", "zn"] and active_row["staged"] == []
        assert "zn" in active_row["instruments"] and active_row["zn_not_none"] is True

    def test_static_code_membership_and_sdk_unchanged(self) -> None:
        runtime = _probe_runtime(None, subscriptions=("rb", "hc"))
        assert runtime.universe_gate.is_auto is False
        runtime.start()
        runtime.on_bar(_sdk_bar("rb", datetime(2025, 12, 8, 9, 0)))
        runtime.on_bar(_sdk_bar("hc", datetime(2025, 12, 8, 9, 0)))
        rows = runtime.state["rows"]
        assert all(row["active"] == ["hc", "rb"] for row in rows)
        assert all(row["exit_only"] == [] and row["staged"] == [] for row in rows)
        assert all(row["entry_blocked"] is False and row["effective"] is None for row in rows)
        assert all(row["instruments"] == ["hc", "rb"] for row in rows)
        assert all(row["rb_mult"] == "10" and row["cu_is_none"] is True for row in rows)
        # static gate 任意时刻/日期恒为订阅集合（旧行为逐位不变）
        state = runtime.universe_gate.state_for_moment(datetime(2024, 1, 1, 21, 0))
        assert state.active == frozenset({"rb", "hc"})
        assert state.exit_only == frozenset() and state.entry_blocked is False


class TestSdkAutoRollingCode:
    def _run(self, tmp_path: Path, code: str, *, warmup_bars: int = 0) -> tuple[Any, dict[str, Any], MinuteFeeder]:
        timeline, catalog = synthetic_timeline(tmp_path)
        feeder = MinuteFeeder()
        spec = make_code_spec(code, warmup_bars=warmup_bars)
        artifact: dict[str, Any] = {}
        report = run_rolling_backtest_job(
            "bt-sdk-rolling",
            spec,
            cost_model=legacy_cost_model(symbols=("rb", "hc", "zn", "cu", "al")),
            load_bars=feeder,
            roll_book=RollBook({}, source_present=False),
            resolve=resolve_universe,
            data_root=tmp_path,
            catalog=catalog,
            day_bars_loader=day_bars_loader,
            artifact_sink=artifact.update,
        )
        return report, artifact, feeder

    def test_hardcoded_old_code_only_trades_rb_and_gate_blocks_exit_only(self, tmp_path: Path) -> None:
        report, artifact, feeder = self._run(tmp_path, CODE_HARDCODED_RB)
        # 旧代码写死 rb：新纳入成员 cu/zn/al 均不被它交易；不自动迁移。
        assert {trade["symbol"] for trade in report.trades} == {"rb"}
        assert [trade["offset"] for trade in report.trades] == ["OPEN"]
        assert report.signal_stats.get("EXECUTED") == 1
        # Dec18 rb 移入 exit-only（零成员日）：旧代码继续 ctx.open("rb") 被父进程门禁拒绝
        assert report.signal_reject_reasons.get("REJECTED:UNIVERSE_EXIT_ONLY", 0) >= 1
        gate = report.config["universe"]["gate"]
        assert gate["rejected_opens"] >= 1
        assert gate["late_open_fills_exit_only"] == 0
        # 父进程仍为所有 active/exit-only 品种喂行情（不因代码硬编码而漏掉新成员门禁）
        assert {"rb", "hc", "zn", "cu", "al"} <= set(feeder.symbols_loaded)
        # Dec19 rb 重回 active 但已持多仓：同向开仓被组合规则忽略，不重复开仓
        assert report.signal_stats.get("IGNORED", 0) >= 1
        assert len([t for t in report.trades if t["offset"] == "OPEN"]) == 1
        assert report.config["universe"]["member_union_count"] == 5
        assert report.config["universe_policy"]["mode"] == "auto_turnover"

    def test_new_sdk_code_trades_new_members_and_closes_on_removal(self, tmp_path: Path) -> None:
        report, artifact, feeder = self._run(tmp_path, CODE_MEMBERSHIP, warmup_bars=1)
        trades = report.trades
        # cu（Dec11 新纳入）被新 SDK 代码交易；移出 Dec18 后仅平仓
        cu = [trade for trade in trades if trade["symbol"] == "cu"]
        assert len(cu) == 2 and cu[0]["offset"] == "OPEN" and cu[1]["offset"] != "OPEN"
        zn = [trade for trade in trades if trade["symbol"] == "zn"]
        assert len(zn) == 2 and zn[0]["offset"] == "OPEN" and zn[1]["offset"] != "OPEN"
        # hc/rb 首日纳入后交易；zc 移出后释放（exit_only 不残留 held）
        assert {trade["symbol"] for trade in trades} == {"rb", "hc", "zn", "cu", "al"}
        universe = report.config["universe"]
        assert universe["exit_only_held_at_end"] == []
        assert {"hc", "zn", "cu", "al"} <= {row["symbol"] for row in universe["exit_only_released"]}
        assert universe["gate"] == {
            "cancelled_open_orders": 0,
            "cancelled_pending_opens": 0,
            "cancelled_resting_opens": 0,
            "cancelled_resting_orders": 0,
            "late_open_fills_exit_only": 0,
            "rejected_opens": 0,
        }
        assert universe["warmup"]["requested_bars"] == 1
        assert universe["warmup"]["insufficient"] is False
        assert artifact["summary"]["warmup"] == universe["warmup"]
