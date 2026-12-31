"""Batch B 验收 W-RU-06/07/09：auto 回测时间轴、门禁分层、流式重放、warmup、报告/artifact、预算。

合成夹具见 ``tests/support/rolling.py``（真实交易日历 + 合成日线/15m bars）。
"""

from __future__ import annotations

import copy
import gzip
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.trading_calendar import TradingCalendarError, trading_day_of
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.roll import RollBook
from futures_trading.trading.application.strategy.backtest import backtest_service, rolling_store
from futures_trading.trading.application.strategy.backtest.backtest_service import BacktestJobSpec
from futures_trading.trading.application.strategy.backtest.rolling_backtest import (
    _NextExecOpenProvider,
    run_rolling_backtest_job,
)
from futures_trading.trading.application.strategy.backtest.rolling_plan import (
    RollingBacktestError,
    build_rolling_timeline,
    check_rolling_memory_budget,
    estimate_rolling_memory_mb,
)
from futures_trading.trading.application.strategy.backtest.runner import BacktestReport
from futures_trading.trading.application.strategy.live.strategy_runtime import StrategyRuntime
from futures_trading.trading.domain.universe import GateState, UniverseGate, UniverseResolution
from tests.support.cost import legacy_cost_model
from tests.support.rolling import (
    CODE_HARDCODED_RB,
    CODE_LAST_BAR_PENDING_OPEN,
    CODE_MEMBERSHIP,
    CODE_OPEN_LIMIT,
    CODE_OPEN_NO_CLOSE,
    CODE_WARMUP_DEPENDENT,
    END,
    POLICY,
    START,
    SYNTH_SYMBOLS,
    TRADING_DAYS,
    MinuteFeeder,
    day_bars_loader,
    make_code_spec,
    make_ir_spec,
    synthetic_timeline,
)

COST_SYMBOLS = ("rb", "hc", "zn", "cu", "al")


def _as_dt(value: Any) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


def _make_bar(symbol: str, ts: datetime, *, minutes: int) -> Bar:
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


def _cost() -> Any:
    return legacy_cost_model(symbols=COST_SYMBOLS)


def _run_case(
    tmp_path: Path,
    spec: Any,
    *,
    feeder: MinuteFeeder | None,
    run_id: str,
    budget_mb: float | None = None,
) -> tuple[Any, dict[str, Any], MinuteFeeder]:
    timeline, catalog = synthetic_timeline(tmp_path)
    feeder = feeder or MinuteFeeder()

    def _resolve(policy: Any, as_of: date, **kwargs: Any) -> UniverseResolution:
        from futures_trading.trading.application.strategy.universe import resolve_universe

        return resolve_universe(policy, as_of, **kwargs)

    artifact: dict[str, Any] = {}
    extra: dict[str, Any] = {"budget_mb": budget_mb} if budget_mb is not None else {}
    report = run_rolling_backtest_job(
        run_id,
        spec,
        cost_model=_cost(),
        load_bars=feeder,
        roll_book=RollBook({}, source_present=False),
        contract_map=None,
        resolve=_resolve,
        data_root=tmp_path,
        catalog=catalog,
        day_bars_loader=day_bars_loader,
        artifact_sink=artifact.update,
        **extra,
    )
    return report, artifact, feeder


def _run_code(
    tmp_path: Path,
    code: str,
    *,
    warmup_bars: int = 0,
    feeder: MinuteFeeder | None = None,
    run_id: str = "bt-rolling-code",
    budget_mb: float | None = 1536.0,
    params: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any], MinuteFeeder]:
    spec = make_code_spec(code, warmup_bars=warmup_bars)
    if params is not None:
        from dataclasses import replace

        spec = replace(spec, params=dict(params))
    return _run_case(tmp_path, spec, feeder=feeder, run_id=run_id, budget_mb=budget_mb)


def _run_ir_case(
    tmp_path: Path,
    *,
    warmup_bars: int = 0,
    feeder: MinuteFeeder | None = None,
    run_id: str = "bt-rolling-ir",
) -> tuple[Any, dict[str, Any], MinuteFeeder]:
    spec = make_ir_spec(warmup_bars=warmup_bars)
    return _run_case(tmp_path, spec, feeder=feeder, run_id=run_id)


# ------------------------------------------------------------------ W-RU-06 时间轴


class TestRollingTimeline:
    def test_entry_removal_degraded_zero_member_and_friday_night(self, tmp_path: Path) -> None:
        timeline, _catalog = synthetic_timeline(tmp_path)
        by_day = {day.effective_trading_day: day for day in timeline.days}
        assert [day.effective_trading_day for day in timeline.days] == list(TRADING_DAYS)
        assert all(
            day.as_of_trading_day == prev_day
            for day, prev_day in zip(timeline.days, [date(2025, 12, 5), *TRADING_DAYS[:-1]], strict=True)
        )

        dec8 = by_day[date(2025, 12, 8)]
        assert dec8.status == "APPLIED" and not dec8.degraded and not dec8.entry_blocked
        assert dec8.active == ("hc", "rb", "zn")
        assert dec8.entered == ("hc", "rb", "zn") and dec8.removed == ()
        assert dec8.exit_only == ()
        # 15m 首根（Dec5 21:00 夜盘）归 Dec8：生效日当天首段即可看到 active。
        assert timeline.gate.state_for_moment(datetime(2025, 12, 5, 21, 0)).active == frozenset({"hc", "rb", "zn"})

        dec11 = by_day[date(2025, 12, 11)]
        assert dec11.active == ("al", "cu", "hc", "rb", "zn")
        assert dec11.entered == ("al", "cu")
        assert dec11.members and all("avg_turnover_yuan" in item for item in dec11.members)
        # cu 高量 200 × close 1000 × multiplier 5 = 1,000,000 恰好等于门槛（>= 边界）
        cu_member = next(item for item in dec11.members if item["symbol"] == "cu")
        assert cu_member["total_turnover_yuan"] == "1000000"
        assert any(score["symbol"] == "cu" for score in dec11.scores)
        assert any(item["symbol"] == "c" and item["reason_code"] == "NO_DAY_DATA" for item in dec11.exclusions)

        dec15 = by_day[date(2025, 12, 15)]
        assert dec15.active == ("al", "cu", "rb")
        assert dec15.removed == ("hc", "zn") and dec15.entered == ()
        assert dec15.exit_only == ("hc", "zn")
        assert dec15.exit_only_reasons["hc"] == "UNIVERSE_REMOVED"
        # 周五 21:00 夜盘归周一 Dec15：用 Dec15 状态（cu/al 仍 active，hc 仅平仓）
        friday_night = timeline.gate.state_for_moment(datetime(2025, 12, 12, 21, 0))
        assert friday_night.active == frozenset({"al", "cu", "rb"})
        assert friday_night.exit_only == frozenset({"hc", "zn"})

        dec17 = by_day[date(2025, 12, 17)]
        assert dec17.status == "DEGRADED" and dec17.degraded and dec17.entry_blocked
        assert dec17.reason == "UNIVERSE_DATA_UNAVAILABLE"
        assert dec17.active == ("al", "cu", "rb")  # 保留上一份成员
        assert dec17.exit_only == ("hc", "zn")
        assert dec17.entered == () and dec17.removed == ()
        assert dec17.retained_from_as_of == date(2025, 12, 15)
        assert [item["symbol"] for item in dec17.members] == ["al", "cu", "rb"]
        assert dec17.snapshot_hash == by_day[date(2025, 12, 16)].snapshot_hash  # 未生成新快照
        assert timeline.gate.state_for_day(date(2025, 12, 17)).entry_blocked is True

        dec18 = by_day[date(2025, 12, 18)]
        assert dec18.status == "APPLIED" and not dec18.entry_blocked and not dec18.degraded
        assert dec18.active == ()  # 合法零成员（evaluated_count>0 且全员低于门槛）
        assert dec18.counts["evaluated"] == 5
        assert dec18.zero_members is True
        assert dec18.removed == ("al", "cu", "rb")
        assert dec18.exit_only == ("al", "cu", "hc", "rb", "zn")

        dec19 = by_day[date(2025, 12, 19)]
        assert dec19.active == ("rb",)
        assert dec19.entered == ("rb",) and dec19.removed == ()
        assert dec19.exit_only == ("al", "cu", "hc", "zn")

        assert timeline.member_union == ("al", "cu", "hc", "rb", "zn")
        assert set(SYNTH_SYMBOLS) <= set(timeline.candidate_union)
        assert timeline.degraded_days == (date(2025, 12, 17),)
        assert timeline.zero_member_days == (date(2025, 12, 18),)
        assert timeline.adjustment_count == 5
        assert timeline.blocked_windows == (
            {
                "start_date": "2025-12-17",
                "end_date": "2025-12-17",
                "trading_day_count": 1,
                "degraded_days": ["2025-12-17"],
                "reason": "UNIVERSE_DATA_UNAVAILABLE",
            },
        )
        assert timeline.evaluated_days == 9
        assert timeline.catalog_digest and len(timeline.catalog_digest) == 64
        assert len(timeline.timeline_hash) == 64

    def test_timeline_hash_deterministic_and_no_wall_clock(self, tmp_path: Path) -> None:
        first, _ = synthetic_timeline(tmp_path)
        second, _ = synthetic_timeline(tmp_path)
        assert first.timeline_hash == second.timeline_hash
        assert first.timeline_core() == second.timeline_core()
        # timeline_core 不含 evaluated_at / 当前时钟字段
        text = json.dumps(first.timeline_core(), ensure_ascii=False)
        assert "evaluated_at" not in text

    def test_calendar_unavailable_is_failed(self, tmp_path: Path) -> None:
        def _broken(_day: date) -> bool:
            raise TradingCalendarError("calendar missing")

        with pytest.raises(RollingBacktestError) as exc:
            build_rolling_timeline(
                POLICY,
                START,
                END,
                is_trading_day=_broken,
                data_root=tmp_path,
                bars_loader=day_bars_loader,
            )
        assert exc.value.code == "UNIVERSE_CALENDAR_UNAVAILABLE"

    def test_all_degraded_fails_no_evaluable_day(self, tmp_path: Path) -> None:
        def _empty_loader(symbol: str, interval: str, start: datetime, end: datetime) -> list[Any]:
            del symbol, interval, start, end
            return []

        with pytest.raises(RollingBacktestError) as exc:
            build_rolling_timeline(
                POLICY,
                START,
                END,
                data_root=tmp_path,
                bars_loader=_empty_loader,
            )
        assert exc.value.code == "UNIVERSE_NO_EVALUABLE_DAY"
        assert "degraded_days" in exc.value.context

    def test_memory_estimate_only_scales_with_peak_concurrency(self, tmp_path: Path) -> None:
        timeline, _ = synthetic_timeline(tmp_path)
        raw = estimate_rolling_memory_mb(timeline, ["15m", "1m"], warmup_bars=20)
        inflated = copy.copy(timeline)
        # candidate_union 从 ~59 扩到 86 不改变估算（未激活候选不加载分钟行情）
        object.__setattr__(inflated, "candidate_union", tuple(f"sym{i}" for i in range(86)))
        assert estimate_rolling_memory_mb(inflated, ["15m", "1m"], warmup_bars=20) == raw
        facts = check_rolling_memory_budget(timeline, ["15m", "1m"], warmup_bars=20, budget_mb=1536.0)
        assert facts["peak_concurrent_symbols"] == 5
        assert facts["estimated_peak_mb"] < 1536.0


# ------------------------------------------------------------------ W-RU-07 CODE 门禁


class TestRollingCodeGate:
    def test_open_rejected_on_exit_only_and_held_at_end(self, tmp_path: Path) -> None:
        report, artifact, feeder = _run_code(tmp_path, CODE_OPEN_NO_CLOSE)
        universe = report.config["universe"]
        assert report.config["universe_policy"] == POLICY
        assert universe["policy_hash"] == artifact["policy_hash"]
        assert universe["timeline_hash"] == artifact["timeline_hash"]
        assert universe["member_union_count"] == 5
        assert universe["adjustment_count"] == 5
        assert universe["blocked_windows"]
        assert universe["degraded_days"] == ["2025-12-17"]
        assert universe["zero_member_days"] == ["2025-12-18"]
        # 移出后持仓未平：hc/cu/al 仅平仓持有到区间末；rb 末日在 active 不算 exit-only held
        held = {row["symbol"]: row for row in universe["exit_only_held_at_end"]}
        assert set(held) == {"hc", "zn", "cu", "al"}
        for symbol in ("hc", "zn", "cu", "al"):
            assert "POSITION_OPEN" in held[symbol]["reasons"]
            assert held[symbol]["exit_only_reason"] == "UNIVERSE_REMOVED"
        assert held["cu"]["position"]["quantity"] == "1"
        # 移出后尝试开仓被父进程门禁拒绝（REJECTED:UNIVERSE_EXIT_ONLY 计数）
        assert report.signal_reject_reasons.get("REJECTED:UNIVERSE_EXIT_ONLY", 0) >= 1
        assert universe["gate"]["rejected_opens"] >= 1
        assert universe["gate"]["late_open_fills_exit_only"] == 0
        # 每个品种只开仓 1 次（加仓/重开被拒）；仅有 OPEN 成交
        opens = [trade for trade in report.trades if trade.get("offset") == "OPEN"]
        closes = [trade for trade in report.trades if trade.get("offset") != "OPEN"]
        assert closes == []
        assert sorted(trade["symbol"] for trade in opens) == ["al", "cu", "hc", "rb", "zn"]
        # 未激活候选不加载分钟数据（candidate_union 含 RETAIL 全集约 59 个）
        assert set(feeder.symbols_loaded) <= set(COST_SYMBOLS)
        assert len(timeline_candidates(artifact)) > 4
        # 报告/artifact 一致
        assert artifact["days"][0]["effective_trading_day"] == "2025-12-08"
        assert artifact["summary"] == universe

    def test_membership_sdk_closes_exit_only_and_releases(self, tmp_path: Path) -> None:
        report, _artifact, feeder = _run_code(tmp_path, CODE_MEMBERSHIP, warmup_bars=2)
        universe = report.config["universe"]
        assert set(feeder.symbols_loaded) <= set(COST_SYMBOLS)
        # hc/cu/al 移出后按 exit-only 平仓；清仓且无活动单后释放；区间末无 held
        assert universe["exit_only_held_at_end"] == []
        released = {row["symbol"] for row in universe["exit_only_released"]}
        assert {"hc", "zn", "cu", "al"} <= released
        trades = report.trades
        for symbol in ("hc", "zn", "cu", "al"):
            rows = [trade for trade in trades if trade["symbol"] == symbol and trade["offset"] != "OPEN"]
            assert rows, f"{symbol} 移出后应允许 CLOSE 成交"
        # hc 仅在 Dec15 生效后平仓一次；cu 在 Dec18 移出后平仓
        hc_closes = [trade for trade in trades if trade["symbol"] == "hc" and trade["offset"] != "OPEN"]
        assert len(hc_closes) == 1
        assert trading_day_of(_as_dt(hc_closes[0]["ts"])) == date(2025, 12, 15)
        zn_closes = [trade for trade in trades if trade["symbol"] == "zn" and trade["offset"] != "OPEN"]
        assert len(zn_closes) == 1
        assert trading_day_of(_as_dt(zn_closes[0]["ts"])) == date(2025, 12, 15)
        cu_closes = [trade for trade in trades if trade["symbol"] == "cu" and trade["offset"] != "OPEN"]
        assert len(cu_closes) == 1
        assert trading_day_of(_as_dt(cu_closes[0]["ts"])) == date(2025, 12, 18)
        # 零成员日 rb 进入 exit-only：允许平仓；次日 Dec19 重新纳入后再开仓
        rb_closes = [trade for trade in trades if trade["symbol"] == "rb" and trade["offset"] != "OPEN"]
        assert any(trading_day_of(_as_dt(trade["ts"])) == date(2025, 12, 18) for trade in rb_closes)
        rb_opens = [trade for trade in trades if trade["symbol"] == "rb" and trade["offset"] == "OPEN"]
        assert any(trading_day_of(_as_dt(trade["ts"])) == date(2025, 12, 19) for trade in rb_opens)
        # 夜盘归属：首笔成交在周五 Dec5 21:15（属于生效日 Dec8 的首段），先于 Dec8 日盘
        first_trade = min(trades, key=lambda row: _as_dt(row["ts"]))
        assert _as_dt(first_trade["ts"]) == datetime(2025, 12, 5, 21, 15)
        assert trading_day_of(_as_dt(first_trade["ts"])) == date(2025, 12, 8)
        # warmup：仅预热不产生成交；报告记录期望/实际根数
        warmup = universe["warmup"]
        assert warmup["requested_bars"] == 2
        assert warmup["insufficient"] is False
        assert warmup["expected_total"] == warmup["actual_total"] == 12  # hc/rb/zn Dec8 + cu/al Dec11 + rb Dec19 重入
        assert any(row["symbol"] == "rb" and row["activation_day"] == "2025-12-19" for row in warmup["entries"])
        assert all(row["actual"] == 2 for row in warmup["entries"])
        for trade in trades:
            assert _as_dt(trade["ts"]) >= datetime(2025, 12, 5, 21, 15)

    def test_warmup_bars_feed_history_but_do_not_trigger_on_bar(self, tmp_path: Path) -> None:
        with_warmup, _artifact, _feeder = _run_code(tmp_path, CODE_WARMUP_DEPENDENT, warmup_bars=2, run_id="bt-warm")
        without, _artifact2, _feeder2 = _run_code(tmp_path, CODE_WARMUP_DEPENDENT, warmup_bars=0, run_id="bt-nowarm")
        first_with = min(_as_dt(trade["ts"]) for trade in with_warmup.trades if trade["symbol"] == "hc")
        first_without = min(_as_dt(trade["ts"]) for trade in without.trades if trade["symbol"] == "hc")
        # warmup=2：首根信号 bar（Dec5 21:00 夜盘）历史=2 warmup+当根=3 → 即时开仓，下一根 21:15 成交
        assert first_with == datetime(2025, 12, 5, 21, 15)
        # warmup=0：需等第 3 根事件 bar（Dec8 09:00）才满 3 根 → 下一根 09:15 成交
        assert first_without == datetime(2025, 12, 8, 9, 15)
        assert with_warmup.config["universe"]["warmup"]["actual_total"] == 10
        assert without.config["universe"]["warmup"]["actual_total"] == 0
        assert without.config["universe"]["warmup"]["insufficient"] is False

    def test_resting_limit_and_pending_open_order_cancelled_on_removal(self, tmp_path: Path) -> None:
        # 1) resting OPEN_LIMIT：hc 移出生效后撤单，不成交
        limit_report, _a1, _f1 = _run_code(tmp_path, CODE_OPEN_LIMIT, run_id="bt-rest")
        resting = limit_report.config["resting"]
        assert resting["cancelled"] >= 1
        assert resting["active_at_end"] == 0
        assert not [trade for trade in limit_report.trades if trade["symbol"] == "hc"]
        gate = limit_report.config["universe"]["gate"]
        assert gate["cancelled_resting_opens"] + gate["cancelled_resting_orders"] >= 1
        assert limit_report.config["universe"]["exit_only_held_at_end"] == []
        assert "hc" in {row["symbol"] for row in limit_report.config["universe"]["exit_only_released"]}

        # 2) broker PENDING 市价开仓单（Dec12 14:30 信号，下一执行 bar 为 Dec15 首根夜盘）：
        #    T 首根前撤单，不得成交。
        pending_report, _a2, _f2 = _run_code(tmp_path, CODE_LAST_BAR_PENDING_OPEN, run_id="bt-pend")
        assert not [trade for trade in pending_report.trades if trade["symbol"] == "hc"]
        gate2 = pending_report.config["universe"]["gate"]
        assert gate2["cancelled_open_orders"] + gate2["cancelled_pending_opens"] >= 1
        assert pending_report.config["universe"]["exit_only_held_at_end"] == []
        assert "hc" in {row["symbol"] for row in pending_report.config["universe"]["exit_only_released"]}

    def test_pending_signal_open_cancelled_before_execution_on_removal(self) -> None:
        gate = UniverseGate(
            {
                date(2025, 12, 5): GateState(
                    active=frozenset({"rb"}),
                    effective_trading_day=date(2025, 12, 5),
                ),
                date(2025, 12, 8): GateState(
                    exit_only=frozenset({"rb"}),
                    entry_blocked=False,
                    effective_trading_day=date(2025, 12, 8),
                ),
            }
        )
        runtime = StrategyRuntime(
            instance_id="si-gate-pending",
            strategy_code=CODE_OPEN_NO_CLOSE,
            params={},
            subscriptions=[{"symbol": "rb", "interval": "1m"}],
            mode="BACKTEST",
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
            state={},
            cost_model=_cost(),
            universe_gate=gate,
        )

        def _one_minute(ts: datetime, close: str = "1000") -> Bar:
            price = Decimal(close)
            return Bar(
                symbol="rb",
                interval_minutes=1,
                ts=ts,
                open=Price(price),
                high=Price(price + Decimal("1")),
                low=Price(price - Decimal("1")),
                close=Price(price),
                volume=Quantity(Decimal("1000")),
            )

        # 周五 15:00（收盘后首分钟定稿 15:01 不可交易）→ 挂起 PENDING（不立即下单）
        runtime.on_bar(_one_minute(datetime(2025, 12, 5, 15, 0)))
        assert len(runtime.pending) == 1
        assert runtime.broker is not None and runtime.broker.orders == {}
        # 周一生效（仅平仓）首根前同步门禁：取消 PENDING OPEN；策略再次开仓也被拒绝
        runtime.on_bar(_one_minute(datetime(2025, 12, 8, 9, 0)))
        assert runtime.pending == {}
        assert runtime.universe_gate_stats["cancelled_pending_opens"] == 1
        assert runtime.universe_gate_stats["rejected_opens"] >= 1
        assert runtime.broker.orders == {}
        ops = runtime.drain_pending_ops()
        cancelled = [op for op in ops if op.get("op") == "transition" and op.get("status") == "CANCELLED"]
        assert cancelled and cancelled[0]["reason"] == "UNIVERSE_EXIT_ONLY"


def timeline_candidates(artifact: dict[str, Any]) -> list[str]:
    return list(artifact["summary"]["candidate_union"])


# ------------------------------------------------------------------ W-RU-07 IR 门禁


class TestRollingIrGate:
    def test_ir_exit_only_close_allowed_pending_cancelled_and_held(self, tmp_path: Path) -> None:
        report, artifact, feeder = _run_ir_case(tmp_path)
        universe = report.config["universe"]
        assert report.config["universe_policy"] == POLICY
        assert universe["timeline_hash"] == artifact["timeline_hash"]
        assert set(feeder.symbols_loaded) <= set(COST_SYMBOLS)

        events = _ir_events(report)
        trades = report.trades
        # hc：Dec8 开多后一直持有；Dec15 移出仅平仓→未平仓持有到末（exit_only_held_at_end）
        hc_trades = [trade for trade in trades if trade["symbol"] == "hc"]
        assert [trade["offset"] for trade in hc_trades] == ["OPEN"]
        held = {row["symbol"]: row for row in universe["exit_only_held_at_end"]}
        assert "hc" in held
        assert "POSITION_OPEN" in held["hc"]["reasons"]
        assert held["hc"]["position"]["quantity"] == "1"

        # cu：Dec11 开多；Dec18 移出后 close=300 触发 LONG->FLAT：exit-only 下 CLOSE 放行并释放
        cu_trades = [trade for trade in trades if trade["symbol"] == "cu"]
        assert [trade["offset"] for trade in cu_trades] == ["OPEN", "CLOSE"]
        assert trading_day_of(_as_dt(cu_trades[1]["ts"])) == date(2025, 12, 18)
        assert "cu" in {row["symbol"] for row in universe["exit_only_released"]}
        assert "cu" not in held

        # zn：Dec12 14:45 的 s2 OPEN intent 在移出生效日 Dec15 首根前取消（exit-only），绝不成交
        assert [trade for trade in trades if trade["symbol"] == "al"] == []
        assert [trade for trade in trades if trade["symbol"] == "zn"] == []
        zn_pending_rejected = [
            event
            for event in events
            if event["event_type"] == "INTENT_REJECTED"
            and event["symbol"] == "zn"
            and event["payload"].get("error_code") == "UNIVERSE_EXIT_ONLY"
            and event["payload"].get("stage") == "pending_before_bar"
        ]
        assert zn_pending_rejected, "zn 的 PENDING OPEN 应在 Dec15 首根前取消"
        zn_cancelled = [
            event
            for event in events
            if event["event_type"] == "INTENT_CANCELLED"
            and event["symbol"] == "zn"
            and event["payload"].get("cancel_reason") == "UNIVERSE_EXIT_ONLY"
        ]
        assert zn_cancelled
        # al：Dec16 14:45 的 s3 OPEN intent 在全局失败日 Dec17 首根前取消（entry blocked），绝不成交
        al_pending_rejected = [
            event
            for event in events
            if event["event_type"] == "INTENT_REJECTED"
            and event["symbol"] == "al"
            and event["payload"].get("error_code") == "UNIVERSE_ENTRY_BLOCKED"
            and event["payload"].get("stage") == "pending_before_bar"
        ]
        assert al_pending_rejected
        al_cancelled = [
            event
            for event in events
            if event["event_type"] == "INTENT_CANCELLED"
            and event["symbol"] == "al"
            and event["payload"].get("cancel_reason") == "UNIVERSE_ENTRY_BLOCKED"
        ]
        assert al_cancelled
        assert universe["gate"]["cancelled_pending_opens"] >= 2
        # 全局失败日（Dec17）所有新开仓被阻断：rb/cu/al/hc 的 OPEN 均记 ENTRY_BLOCKED
        blocked_reject = [
            event
            for event in events
            if event["event_type"] == "INTENT_REJECTED"
            and event["payload"].get("error_code") == "UNIVERSE_ENTRY_BLOCKED"
            and event["payload"].get("stage") == "signal"
            and datetime(2025, 12, 16, 21, 0) <= event["ts"] <= datetime(2025, 12, 17, 15, 0)
        ]
        assert {event["symbol"] for event in blocked_reject} >= {"rb", "cu", "hc"}

        # 信号→intent 阶段：hc/rb 移出后仍尝试 OPEN 的规则动作被拒（cu 移出后按 close<400 走 CLOSE）
        signal_reject = [
            event
            for event in events
            if event["event_type"] == "INTENT_REJECTED"
            and event["payload"].get("error_code") == "UNIVERSE_EXIT_ONLY"
            and event["payload"].get("stage") == "signal"
            and event["symbol"] in {"hc", "cu", "rb"}
        ]
        assert {event["symbol"] for event in signal_reject} == {"hc", "rb"}
        assert universe["gate"]["rejected_opens"] >= 3

        # DEC18 零成员日 rb 仅平仓（无新开仓成交）；Dec19 rb 重回 active 但已持多仓不重复开
        rb_opens = [trade for trade in trades if trade["symbol"] == "rb" and trade["offset"] == "OPEN"]
        assert len(rb_opens) == 1
        assert trading_day_of(_as_dt(rb_opens[0]["ts"])) == date(2025, 12, 8)
        assert "rb" not in held  # 末日 Dec19 rb active，不属于 exit-only held
        # 报告口径：IR 静态字段与 auto 摘要共存；lookahead PASS
        assert report.config["lookahead_check"]["status"] == "PASS"
        assert report.config["roll_adjust"] == "none"
        assert report.config["universe"]["non_pit"] is True
        assert "non_pit_note" in universe

    def test_ir_warmup_registered_but_never_emits(self, tmp_path: Path) -> None:
        report, artifact, _feeder = _run_ir_case(tmp_path, warmup_bars=1, run_id="bt-ir-warm")
        universe = report.config["universe"]
        warmup = universe["warmup"]
        assert report.config["warmup_bars"] == 1
        assert warmup["requested_bars"] == 1
        assert warmup["expected_total"] == 5 and warmup["actual_total"] == 5
        assert all(row["actual"] == 1 for row in warmup["entries"])
        # warmup 只登记指标缓存：不产生事件/成交；首个事件与成交都在 Dec5 21:15 之后
        events = _ir_events(report)
        assert events
        assert min(event["ts"] for event in events) >= datetime(2025, 12, 5, 21, 15)
        assert min(_as_dt(trade["ts"]) for trade in report.trades) >= datetime(2025, 12, 5, 21, 15)
        assert artifact["days"][0]["active"] == ["hc", "rb", "zn"]


def _ir_events(report: Any) -> list[dict[str, Any]]:
    # IR 回测报告带结构化事件（原样进 timeline.parquet 的同一 schema）。
    return list(report.timeline)


# ------------------------------------------------------------------ W-RU-06 报告/artifact + W-RU-09 预算


class TestRollingReportBudget:
    def test_artifact_gzip_roundtrip_deterministic_and_static_not_applicable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rolling_store, "BACKTEST_ROOT", tmp_path / "backtest")
        timeline, _ = synthetic_timeline(tmp_path)
        feeder = MinuteFeeder()
        spec = make_code_spec(CODE_MEMBERSHIP, warmup_bars=2)

        def _resolve(policy: Any, as_of: date, **kwargs: Any) -> UniverseResolution:
            from futures_trading.trading.application.strategy.universe import resolve_universe

            return resolve_universe(policy, as_of, **kwargs)

        run1 = run_rolling_backtest_job(
            "bt-art-1",
            spec,
            cost_model=_cost(),
            load_bars=feeder,
            roll_book=RollBook({}, source_present=False),
            resolve=_resolve,
            data_root=tmp_path,
            catalog=build_catalog_snapshot_cached(),
            day_bars_loader=day_bars_loader,
        )
        path1 = rolling_store.universe_timeline_path("bt-art-1")
        assert path1.is_file() and path1.name == "universe_timeline.json.gz"
        raw1 = path1.read_bytes()
        loaded = rolling_store.load_universe_timeline("bt-art-1")
        assert loaded is not None
        assert loaded["run_id"] == "bt-art-1"
        assert loaded["universe_policy"] == POLICY
        assert loaded["timeline_hash"] == timeline.timeline_hash == run1.config["universe"]["timeline_hash"]
        assert loaded["summary"] == run1.config["universe"]
        assert [day["effective_trading_day"] for day in loaded["days"]] == [day.isoformat() for day in TRADING_DAYS]
        degraded = next(day for day in loaded["days"] if day["effective_trading_day"] == "2025-12-17")
        assert degraded["degraded"] is True and degraded["entry_blocked"] is True
        assert degraded["active"] == ["al", "cu", "rb"]
        zero = next(day for day in loaded["days"] if day["effective_trading_day"] == "2025-12-18")
        assert zero["active"] == [] and zero["status"] == "APPLIED" and zero["members"] == []
        dec15 = next(day for day in loaded["days"] if day["effective_trading_day"] == "2025-12-15")
        assert dec15["removed"] == ["hc", "zn"] and dec15["exit_only"] == ["hc", "zn"]
        assert any(
            item["symbol"] == "hc" and item["reason_code"] == "THRESHOLD_NOT_MET"
            for item in next(day for day in loaded["days"] if day["effective_trading_day"] == "2025-12-15")[
                "exclusions"
            ]
        )
        # gzip 字节级可复现：同 payload 重存字节相同
        rolling_store.save_universe_timeline("bt-art-1", loaded)
        assert rolling_store.universe_timeline_path("bt-art-1").read_bytes() == raw1
        with gzip.open(path1, "rb") as handle:
            assert json.loads(handle.read().decode("utf-8")) == loaded
        # 重跑：timeline_hash 与报告 summary 一致，artifact 内容确定性（run_id 之外逐字段相同）
        run2 = run_rolling_backtest_job(
            "bt-art-2",
            spec,
            cost_model=_cost(),
            load_bars=MinuteFeeder(),
            roll_book=RollBook({}, source_present=False),
            resolve=_resolve,
            data_root=tmp_path,
            catalog=build_catalog_snapshot_cached(),
            day_bars_loader=day_bars_loader,
        )
        loaded2 = rolling_store.load_universe_timeline("bt-art-2")
        assert run1.config["universe"]["timeline_hash"] == run2.config["universe"]["timeline_hash"]
        assert loaded2 is not None and loaded2["days"] == loaded["days"] and loaded2["summary"] == loaded["summary"]
        # 同 run_id 同 payload 重存字节级一致（gzip mtime=0）
        rolling_store.save_universe_timeline("bt-art-1", loaded)
        assert rolling_store.universe_timeline_path("bt-art-1").read_bytes() == raw1
        assert rolling_store.delete_universe_timeline("bt-art-1") is True
        assert rolling_store.load_universe_timeline("bt-art-1") is None
        assert rolling_store.delete_universe_timeline("bt-art-1") is False

    def test_memory_budget_exceeded_is_explicit_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        timeline, catalog = synthetic_timeline(tmp_path)
        feeder = MinuteFeeder()
        spec = make_code_spec(CODE_HARDCODED_RB)
        monkeypatch.setenv("ATS_ROLLING_BACKTEST_BUDGET_MB", "1")
        artifact: dict[str, Any] = {}
        with pytest.raises(RollingBacktestError) as exc:
            run_rolling_backtest_job(
                "bt-budget",
                spec,
                cost_model=_cost(),
                load_bars=feeder,
                roll_book=RollBook({}, source_present=False),
                data_root=tmp_path,
                catalog=catalog,
                day_bars_loader=day_bars_loader,
                artifact_sink=artifact.update,
            )
        assert exc.value.code == "ROLLING_BACKTEST_MEMORY_LIMIT"
        assert "estimated_peak_mb" in exc.value.context
        assert exc.value.context["estimated_peak_mb"] > exc.value.context["budget_mb"]
        assert feeder.calls == []  # 预算失败在加载分钟数据之前
        assert artifact == {}
        # 默认预算下同一任务可运行且不加载未激活候选
        monkeypatch.delenv("ATS_ROLLING_BACKTEST_BUDGET_MB", raising=False)
        report = run_rolling_backtest_job(
            "bt-budget-ok",
            spec,
            cost_model=_cost(),
            load_bars=feeder,
            roll_book=RollBook({}, source_present=False),
            data_root=tmp_path,
            catalog=catalog,
            day_bars_loader=day_bars_loader,
            artifact_sink=artifact.update,
        )
        assert report.config["universe"]["memory"]["budget_mb"] == 1536.0
        assert set(feeder.symbols_loaded) <= set(COST_SYMBOLS)

    def test_code_report_static_fields_not_added_for_static_spec(self) -> None:
        # static 请求快照不出现 universe_policy；auto 才有
        static = BacktestJobSpec.from_dict({"symbols": ["rb"], "interval": "day"})
        assert static.universe_policy is None
        assert "universe_policy" not in static.to_dict()
        auto = make_code_spec(CODE_HARDCODED_RB)
        assert auto.to_dict()["universe_policy"] == POLICY
        assert auto.to_dict()["symbols"] == []


def build_catalog_snapshot_cached() -> Any:
    from futures_trading.trading.application.strategy.universe import build_catalog_snapshot

    return build_catalog_snapshot()


class _AutoRunRedis:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def set(self, key: str, value: Any, **_kwargs: Any) -> None:
        self.values[key] = value

    def exists(self, key: str) -> int:
        return int(key in self.values)

    def close(self) -> None:
        return None


class TestRunJobAutoDispatch:
    def test_auto_ir_dispatch_cleans_old_artifacts_and_writes_new(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = make_ir_spec()
        events: list[tuple[str, Any]] = []
        saved_artifacts: list[tuple[str, dict[str, Any]]] = []
        saved_timeline: list[tuple[str, list[dict[str, Any]]]] = []
        fake_redis = _AutoRunRedis()
        monkeypatch.setattr(backtest_service.redis_sync, "from_url", lambda *_a, **_k: fake_redis)
        monkeypatch.setattr(
            backtest_service,
            "delete_universe_timeline",
            lambda run_id: events.append(("delete_artifact", run_id)) or True,
        )
        monkeypatch.setattr(
            backtest_service,
            "delete_timeline",
            lambda run_id: events.append(("delete_timeline", run_id)) or True,
        )
        monkeypatch.setattr(
            backtest_service,
            "save_universe_timeline",
            lambda run_id, payload: saved_artifacts.append((run_id, payload)),
        )
        monkeypatch.setattr(
            backtest_service,
            "save_timeline",
            lambda run_id, timeline: saved_timeline.append((run_id, timeline)) or None,
        )
        monkeypatch.setattr(backtest_service, "save_equity_curve", lambda *_a, **_k: None)

        def _fake_rolling(
            run_id: str,
            got_spec: Any,
            *,
            cost_model: Any,
            progress_callback: Any,
            cancel_check: Any,
            artifact_sink: Any,
        ) -> BacktestReport:
            del cost_model, cancel_check
            assert got_spec.strategy_kind == "IR"
            assert got_spec.universe_policy == POLICY
            assert got_spec.symbols == ()
            progress_callback(50)
            payload = {"run_id": run_id, "schema_version": 1, "days": []}
            artifact_sink(payload)
            events.append(("ran", run_id))
            return BacktestReport(
                run_id=run_id,
                config={"universe": {"mode": "auto_turnover"}, "universe_policy": POLICY},
                metrics={},
                timeline=[{"seq": 1, "event_type": "CONDITION_TRUE"}],
            )

        monkeypatch.setattr(backtest_service, "_run_rolling_job", _fake_rolling)
        report = backtest_service.run_job("bt-auto-run", spec.to_dict(), cost_model=_cost())
        assert report.run_id == "bt-auto-run"
        assert events[0] == ("delete_artifact", "bt-auto-run")
        assert events[1] == ("delete_timeline", "bt-auto-run")
        assert events[2] == ("ran", "bt-auto-run")
        assert saved_artifacts == [("bt-auto-run", {"run_id": "bt-auto-run", "schema_version": 1, "days": []})]
        assert saved_timeline and saved_timeline[0][0] == "bt-auto-run"
        assert saved_timeline[0][1] == [{"seq": 1, "event_type": "CONDITION_TRUE"}]
        assert fake_redis.values and 50 in fake_redis.values.values()

    def test_auto_failure_leaves_no_artifact_or_timeline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = make_code_spec(CODE_HARDCODED_RB)
        events: list[tuple[str, Any]] = []
        fake_redis = _AutoRunRedis()
        monkeypatch.setattr(backtest_service.redis_sync, "from_url", lambda *_a, **_k: fake_redis)
        monkeypatch.setattr(
            backtest_service,
            "delete_universe_timeline",
            lambda run_id: events.append(("delete_artifact", run_id)) or True,
        )
        monkeypatch.setattr(
            backtest_service,
            "save_universe_timeline",
            lambda run_id, _payload: events.append(("save_artifact", run_id)),
        )
        monkeypatch.setattr(backtest_service, "save_timeline", lambda *_a, **_k: events.append(("save_tl", None)))
        monkeypatch.setattr(backtest_service, "save_equity_curve", lambda *_a, **_k: events.append(("save_eq", None)))

        def _failing(*_a: Any, **_k: Any) -> BacktestReport:
            raise RollingBacktestError("ROLLING_BACKTEST_MEMORY_LIMIT", "boom")

        monkeypatch.setattr(backtest_service, "_run_rolling_job", _failing)
        with pytest.raises(RollingBacktestError) as exc:
            backtest_service.run_job("bt-auto-fail", spec.to_dict(), cost_model=_cost())
        assert exc.value.code == "ROLLING_BACKTEST_MEMORY_LIMIT"
        assert events == [("delete_artifact", "bt-auto-fail")]
        assert "save_artifact" not in [name for name, _ in events]
        assert "save_tl" not in [name for name, _ in events]
        assert "save_eq" not in [name for name, _ in events]


def test_next_exec_open_provider_strict_and_immediate_1m() -> None:
    """执行 bar 开盘查找：15m→15m 严格晚于信号收盘；1m→1m 含同时刻且多规则共享。"""
    base = datetime(2025, 12, 8, 9, 0)
    bars_15m = [_make_bar("rb", base + timedelta(minutes=15 * i), minutes=15) for i in range(5)]
    bars_1m = [_make_bar("rb", base + timedelta(minutes=i), minutes=1) for i in range(6)]

    def _loader_for(rows: list[Bar]) -> Any:
        def _load(symbol: str, interval: str, start: datetime, end: datetime) -> list[Bar]:
            del interval
            return [bar for bar in rows if bar.symbol == symbol and start <= bar.ts < end]

        return _load

    end = datetime(2025, 12, 9, 0, 0)
    p15 = _NextExecOpenProvider(_loader_for(bars_15m), "15m", range_end=end)
    # 09:00 bar 收盘 09:15：严格晚于 09:15 的下一根执行 bar 是 09:30 开盘
    assert p15("rb", base + timedelta(minutes=15), "15m") == base + timedelta(minutes=30)
    # 同一 close_ts 的第二个规则（共享查找）仍返回 09:30
    assert p15("rb", base + timedelta(minutes=15), "15m") == base + timedelta(minutes=30)
    # 下一信号 09:30 收盘 09:45：严格晚于 09:45 → 10:00
    assert p15("rb", base + timedelta(minutes=45), "15m") == base + timedelta(minutes=60)
    # 末根之后无执行 bar → None（由 runtime 记 EXECUTION_BAR_MISSING）
    assert p15("rb", base + timedelta(minutes=75), "15m") is None

    p1 = _NextExecOpenProvider(_loader_for(bars_1m), "1m", range_end=end)
    # 1m→1m 即时口径：09:02 即信号 09:01 收盘后的执行 bar，多规则共享同一根
    assert p1("rb", base + timedelta(minutes=2), "1m") == base + timedelta(minutes=2)
    assert p1("rb", base + timedelta(minutes=2), "1m") == base + timedelta(minutes=2)
    assert p1("rb", base + timedelta(minutes=3), "1m") == base + timedelta(minutes=3)


def test_rolling_code_market_fill_uses_next_raw_open(tmp_path: Path) -> None:
    """回归：rolling CODE 回测买单必须按下一根 raw 执行 bar 开盘价成交（MARKET），
    不得走默认 LIMIT 把复权信号 bar 的 close 当成成交价。"""
    from dataclasses import replace

    from futures_trading.common.types import Price
    from tests.support.rolling import synthetic_15m_bars

    bars = synthetic_15m_bars()
    rb = list(bars["rb"])
    sig_ts = datetime(2025, 12, 5, 21, 0)
    fill_ts = datetime(2025, 12, 5, 21, 15)
    idx = next(i for i, bar in enumerate(rb) if bar.ts == sig_ts)
    assert rb[idx + 1].ts == fill_ts
    # 信号 bar close 仍为 1000；下一执行 bar open 抬到 1005，用来区分 MARKET 与 LIMIT。
    rb[idx + 1] = replace(
        rb[idx + 1],
        open=Price(Decimal("1005")),
        high=Price(Decimal("1008")),
        low=Price(Decimal("1000")),
        close=Price(Decimal("1004")),
    )
    bars["rb"] = rb
    report, _artifact, _feeder = _run_code(
        tmp_path,
        CODE_OPEN_NO_CLOSE,
        feeder=MinuteFeeder(bars),
        run_id="bt-market-fill",
    )
    rb_opens = [
        t for t in report.trades if t.get("symbol") == "rb" and t.get("offset") == "OPEN" and _as_dt(t["ts"]) == fill_ts
    ]
    assert rb_opens, report.trades[:4]
    # 旧实现（LIMIT）会在信号 bar close=1000 成交；MARKET 应为下一根 open=1005。
    assert Decimal(str(rb_opens[0]["price"])) >= Decimal("1004")


def test_rolling_code_priority_batch_enforces_sector_cap(tmp_path: Path) -> None:
    """回归：priority 模式必须走 runtime.on_signal_batch，同时间戳开仓按板块 cap=1 分配；
    逐个 on_signal_bar 会同时开 rb+hc+zn（旧 bug）。"""
    report, _artifact, _feeder = _run_code(
        tmp_path,
        CODE_OPEN_NO_CLOSE,
        run_id="bt-priority-batch",
        params={"allocation_mode": "priority", "sector_cap": 1, "max_positions": 0},
    )
    first_day_opens = [
        t for t in report.trades if t.get("offset") == "OPEN" and _as_dt(t["ts"]) < datetime(2025, 12, 8, 15, 0)
    ]
    opened = {str(t["symbol"]) for t in first_day_opens}
    # 黑色系 rb/hc 同板块，sector_cap=1 下最多开一个；有色 zn 可独立开。
    assert not {"rb", "hc"} <= opened, opened
    assert len(first_day_opens) <= 2, first_day_opens
