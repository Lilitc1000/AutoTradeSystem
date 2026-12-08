"""批次 3 A3：扫描候选规范化、线性执行、稳定排序、部分失败与可复现。

覆盖 E12-3-02 后端部分：候选顺序/参数升序、同一时刻至多一个候选、
单候选失败不丢全部、0 成功 422、``signal<execution`` 合法、候选上限。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.trading.application.roll import RollBook
from futures_trading.trading.application.strategy.backtest import scan as scan_service
from futures_trading.trading.application.strategy.backtest.scan import (
    ScanCandidate,
    ScanData,
    ScanPlan,
    ScanRequestError,
    normalize_scan,
    scan_candidates,
)
from tests.support.cost import legacy_cost_model


def _raw(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "symbols": ["rb"],
        "signal_intervals": ["day"],
        "execution_interval": "day",
        "params": {"fast_window": 5, "slow_window": 20, "atr_window": 20},
        "grid": {"fast_window": [5, 10]},
        "initial_capital": "1000000",
        "risk_per_trade_pct": "0.01",
        "stop_multiplier": "2",
    }
    payload.update(overrides)
    return payload


def _plan(**overrides: Any) -> ScanPlan:
    return normalize_scan(_raw(**overrides))


def _empty_data() -> ScanData:
    return ScanData(
        signal_bars={},
        execution_bars={},
        instruments={},
        roll_book=RollBook({}),
    )


def test_signal_intervals_deduped_and_sorted() -> None:
    plan = _plan(
        signal_intervals=["day", "15m", "day", "5m"],
        execution_interval="1m",
        grid={"fast_window": [10, 5]},
    )
    assert plan.signal_intervals == ("5m", "15m", "day")
    assert [candidate.signal_interval for candidate in plan.candidates] == [
        "5m",
        "5m",
        "15m",
        "15m",
        "day",
        "day",
    ]
    assert [candidate.params["fast_window"] for candidate in plan.candidates] == [
        5,
        10,
        5,
        10,
        5,
        10,
    ]
    assert [candidate.candidate_index for candidate in plan.candidates] == list(range(6))


def test_signal_intervals_empty_is_422() -> None:
    with pytest.raises(ScanRequestError) as exc:
        _plan(signal_intervals=[])
    assert exc.value.code == "SCAN_SIGNAL_INTERVALS_EMPTY"


def test_signal_intervals_too_many_is_422() -> None:
    with pytest.raises(ScanRequestError) as exc:
        _plan(signal_intervals=["1m", "3m", "5m", "15m", "30m"])
    assert exc.value.code == "SCAN_SIGNAL_INTERVALS_TOO_MANY"


def test_signal_interval_unknown_is_422() -> None:
    with pytest.raises(ScanRequestError) as exc:
        _plan(signal_intervals=["2h"])
    assert exc.value.code == "SCAN_SIGNAL_INTERVAL_INVALID"


def test_execution_slower_than_signal_is_allowed() -> None:
    plan = _plan(signal_intervals=["15m"], execution_interval="60m")
    assert plan.execution_interval == "60m"
    assert plan.signal_intervals == ("15m",)


def test_execution_interval_unknown_is_422() -> None:
    with pytest.raises(ScanRequestError) as exc:
        _plan(execution_interval="2h")
    assert exc.value.code == "SCAN_EXECUTION_INTERVAL_INVALID"


def test_candidate_cap_is_422() -> None:
    fast = list(range(1, 21))
    slow = list(range(21, 41))
    with pytest.raises(ScanRequestError) as exc:
        _plan(
            signal_intervals=["5m", "15m"],
            execution_interval="1m",
            grid={"fast_window": fast, "slow_window": slow},
        )
    assert exc.value.code == "SCAN_TOO_MANY_CANDIDATES"


def test_single_grid_value_cap_is_422() -> None:
    with pytest.raises(ScanRequestError) as exc:
        _plan(grid={"fast_window": list(range(1, 22))})
    assert exc.value.code == "SCAN_TOO_MANY_CANDIDATES"


@pytest.mark.parametrize(
    "grid",
    [
        {},
        {"fast_window": []},
        {"fast_window": [5, 10], "slow_window": [20], "atr_window": [20]},
        {"unknown": [1]},
        {"fast_window": [0]},
        {"fast_window": ["abc"]},
    ],
)
def test_invalid_grid_is_422(grid: dict[str, list[Any]]) -> None:
    with pytest.raises(ScanRequestError) as exc:
        _plan(grid=grid)
    assert exc.value.code in {"SCAN_GRID_INVALID", "SCAN_TOO_MANY_CANDIDATES"}


def test_invalid_param_combination_is_422() -> None:
    with pytest.raises(ScanRequestError) as exc:
        _plan(grid={"fast_window": [30]})
    assert exc.value.code == "SCAN_GRID_INVALID"
    with pytest.raises(ScanRequestError) as exc:
        _plan(grid={"atr_window": [1]})
    assert exc.value.code == "SCAN_GRID_INVALID"


def test_candidates_execute_linearly_one_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(signal_intervals=["5m", "15m"], execution_interval="1m", grid={"fast_window": [5, 10]})
    active = 0
    max_active = 0
    seen: list[int] = []

    def _start(candidate: ScanCandidate) -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        seen.append(candidate.candidate_index)

    def _end(_candidate: ScanCandidate) -> None:
        nonlocal active
        active -= 1

    def _fake_execute(
        _plan: ScanPlan,
        _data: ScanData,
        _cost: Any,
        candidate: ScanCandidate,
    ) -> dict[str, Any]:
        assert active == 1
        return {
            "candidate_index": candidate.candidate_index,
            "signal_interval": candidate.signal_interval,
            "execution_interval": _plan.execution_interval,
            "params": {key: str(value) for key, value in candidate.params.items()},
            "total_return_pct": "0",
            "max_drawdown_pct": "0",
            "sharpe": "0",
            "round_trips": 0,
        }

    monkeypatch.setattr(scan_service, "_execute_candidate", _fake_execute)
    execution = scan_candidates(
        plan,
        _empty_data(),
        legacy_cost_model(),
        on_start=_start,
        on_end=_end,
    )
    assert max_active == 1
    assert seen == list(range(len(plan.candidates)))
    assert len(execution.results) == len(plan.candidates)
    assert execution.failures == []


def test_results_are_stable_and_sorted(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan(signal_intervals=["5m", "15m"], execution_interval="1m", grid={"fast_window": [5, 10]})
    scores = {0: ("0.5", "1.0"), 1: ("0.9", "2.0"), 2: ("0.5", "3.0"), 3: ("0.1", "4.0")}

    def _fake_execute(
        _plan: ScanPlan,
        _data: ScanData,
        _cost: Any,
        candidate: ScanCandidate,
    ) -> dict[str, Any]:
        sharpe, total = scores[candidate.candidate_index]
        return {
            "candidate_index": candidate.candidate_index,
            "signal_interval": candidate.signal_interval,
            "execution_interval": _plan.execution_interval,
            "params": {key: str(value) for key, value in candidate.params.items()},
            "total_return_pct": total,
            "max_drawdown_pct": f"-{candidate.candidate_index + 1}",
            "sharpe": sharpe,
            "round_trips": 1,
        }

    monkeypatch.setattr(scan_service, "_execute_candidate", _fake_execute)
    first = scan_candidates(plan, _empty_data(), legacy_cost_model())
    second = scan_candidates(plan, _empty_data(), legacy_cost_model())
    assert first.results == second.results
    assert [row["candidate_index"] for row in first.results] == [1, 2, 0, 3]


def test_single_candidate_failure_keeps_successes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(grid={"fast_window": [5, 10, 15]})

    def _fake_execute(
        _plan: ScanPlan,
        _data: ScanData,
        _cost: Any,
        candidate: ScanCandidate,
    ) -> dict[str, Any]:
        if candidate.params["fast_window"] == 10:
            raise ValueError("数据缺口")
        return {
            "candidate_index": candidate.candidate_index,
            "signal_interval": candidate.signal_interval,
            "execution_interval": _plan.execution_interval,
            "params": {key: str(value) for key, value in candidate.params.items()},
            "total_return_pct": "1.0",
            "max_drawdown_pct": "-1.0",
            "sharpe": "1.0",
            "round_trips": 2,
        }

    monkeypatch.setattr(scan_service, "_execute_candidate", _fake_execute)
    execution = scan_candidates(plan, _empty_data(), legacy_cost_model())
    assert len(execution.results) == 2
    assert len(execution.failures) == 1
    assert execution.failures[0]["code"] == "CANDIDATE_FAILED"
    assert execution.failures[0]["params"]["fast_window"] == "10"
    response = scan_service.build_scan_response(plan, execution)
    assert response["partial"] is True
    assert response["evaluated_count"] == response["candidate_count"] == 3


def test_all_candidates_failed_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan()

    def _always_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("候选崩溃")

    monkeypatch.setattr(scan_service, "_execute_candidate", _always_fail)
    with pytest.raises(ScanRequestError) as exc:
        scan_candidates(plan, _empty_data(), legacy_cost_model())
    assert exc.value.code == "SCAN_ALL_CANDIDATES_FAILED"


def test_execution_bars_are_loaded_for_execution_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(signal_intervals=["15m"], execution_interval="5m")
    calls: list[str] = []

    def _fake_load_bars(symbol: str, interval: str) -> list[Bar]:
        calls.append(f"{symbol}:{interval}")
        minutes = 1440 if interval == "day" else int(interval.removesuffix("m"))
        return [_bar(minutes, datetime(2026, 1, 5, 9, 0))]

    monkeypatch.setattr(scan_service, "load_bars", _fake_load_bars)
    monkeypatch.setattr(scan_service, "get_instrument", lambda _symbol: object())
    monkeypatch.setattr(
        scan_service, "_load_scan_roll_book", lambda _start, _end: RollBook({})
    )
    data = scan_service.load_scan_data(plan)
    assert ("rb", 15) in data.signal_bars
    assert data.execution_bars["rb"][0].interval_minutes == 5
    assert "rb:15m" in calls and "rb:5m" in calls


def test_builtin_multiperiod_scan_runs_real_engine() -> None:
    """15m 信号 × 5m 执行真实跑 A2 引擎；结果行标注两周期。"""
    signal_bars = _make_bars("15m", datetime(2026, 1, 5, 9, 0), 60, Decimal("3400"), Decimal("2"))
    execution_bars = _make_bars(
        "5m", datetime(2026, 1, 5, 9, 0), 180, Decimal("3400"), Decimal("0.6")
    )
    plan = normalize_scan(
        _raw(
            signal_intervals=["15m"],
            execution_interval="5m",
            params={"fast_window": 2, "slow_window": 5, "atr_window": 2},
            grid={"fast_window": [2]},
        )
    )
    data = ScanData(
        signal_bars={("rb", 15): signal_bars},
        execution_bars={"rb": execution_bars},
        instruments={"rb": _instrument()},
        roll_book=RollBook({}),
    )
    execution = scan_candidates(plan, data, legacy_cost_model())
    assert len(execution.results) == 1
    row = execution.results[0]
    assert row["signal_interval"] == "15m"
    assert row["execution_interval"] == "5m"
    assert set(row) == {
        "candidate_index",
        "signal_interval",
        "execution_interval",
        "params",
        "total_return_pct",
        "max_drawdown_pct",
        "sharpe",
        "round_trips",
        "pending_stats",
    }


def test_roll_adjust_defaults_to_ratio() -> None:
    """B-5：扫描口径与回测任务一致，未传时默认 ratio。"""
    assert _plan().roll_adjust == "ratio"


@pytest.mark.parametrize("mode", ["difference", "ratio", "none"])
def test_roll_adjust_accepted(mode: str) -> None:
    assert _plan(roll_adjust=mode).roll_adjust == mode


def test_invalid_roll_adjust_is_422() -> None:
    with pytest.raises(ScanRequestError) as exc:
        _plan(roll_adjust="backward")
    assert exc.value.code == "SCAN_ROLL_ADJUST_INVALID"


def test_roll_adjust_reaches_engine_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """plan.roll_adjust 原样进入 BacktestConfig 与引擎，不被硬编码覆盖。"""
    signal_bars = _make_bars(
        "15m", datetime(2026, 1, 5, 9, 0), 60, Decimal("3400"), Decimal("2")
    )
    execution_bars = _make_bars(
        "5m", datetime(2026, 1, 5, 9, 0), 180, Decimal("3400"), Decimal("0.6")
    )
    plan = normalize_scan(
        _raw(
            signal_intervals=["15m"],
            execution_interval="5m",
            params={"fast_window": 2, "slow_window": 5, "atr_window": 2},
            grid={"fast_window": [2]},
            roll_adjust="none",
        )
    )
    data = ScanData(
        signal_bars={("rb", 15): signal_bars},
        execution_bars={"rb": execution_bars},
        instruments={"rb": _instrument()},
        roll_book=RollBook({}),
    )
    seen: dict[str, Any] = {}
    original = scan_service.MultiPeriodBacktestEngine

    class _SpyEngine(original):  # type: ignore[misc, valid-type]
        def __init__(
            self,
            runtime: Any,
            signal_bars: Any,
            execution_bars: Any,
            **kwargs: Any,
        ) -> None:
            seen["engine_roll_adjust"] = kwargs.get("roll_adjust")
            seen["config_roll_adjust"] = runtime.config.roll_adjust
            super().__init__(runtime, signal_bars, execution_bars, **kwargs)

    monkeypatch.setattr(scan_service, "MultiPeriodBacktestEngine", _SpyEngine)
    execution = scan_candidates(plan, data, legacy_cost_model())
    assert seen == {"engine_roll_adjust": "none", "config_roll_adjust": "none"}
    assert len(execution.results) == 1


def test_uppercase_event_key_matches_lowercase_scan_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B-2：/scan 路径同样必须命中大写事件 key（``RB``）与小写用户 symbol（``rb``）。

    扫描真实使用的是 ``BuiltinSignalRuntime`` + ``MultiPeriodBacktestEngine``；
    用 spy 截获引擎结果，断言内置换月协调器确实处理到该品种事件（空仓也应有
    ``SKIPPED_NO_POSITION`` 行），证明 ``RollBook.events("rb")`` 的兜底结果
    进入了执行路径，而不是只在校验接口层命中。
    """
    from futures_trading.trading.application.roll import RollEvent

    captured: list[Any] = []
    original = scan_service.MultiPeriodBacktestEngine

    class _SpyEngine(original):  # type: ignore[misc, valid-type]
        def run(self) -> Any:  # 透传结果，仅记录
            result = super().run()
            captured.append(result)
            return result

    monkeypatch.setattr(scan_service, "MultiPeriodBacktestEngine", _SpyEngine)
    signal_bars = _make_bars(
        "15m", datetime(2026, 1, 5, 9, 0), 60, Decimal("3400"), Decimal("2")
    )
    execution_bars = _make_bars(
        "5m", datetime(2026, 1, 5, 9, 0), 180, Decimal("3400"), Decimal("0.6")
    )
    plan = normalize_scan(
        _raw(
            signal_intervals=["15m"],
            execution_interval="5m",
            params=_SCAN_PARAMS,
            grid={"fast_window": [2]},
        )
    )
    event = RollEvent(
        symbol="RB",
        ts=execution_bars[0].ts,
        old_contract="rb9999",
        new_contract="rb9999",
        old_price=Decimal("3400"),
        new_price=Decimal("3400"),
    )
    data = ScanData(
        signal_bars={("rb", 15): signal_bars},
        execution_bars={"rb": execution_bars},
        instruments={"rb": _instrument()},
        roll_book=RollBook({"RB": [event]}),
    )
    execution = scan_candidates(plan, data, legacy_cost_model())

    assert len(execution.results) == 1
    assert captured, "spy 未捕获到扫描引擎运行"
    rows = captured[0].roll_events
    assert any(row["symbol"] == "rb" for row in rows)


_METRIC_KEYS = ("total_return_pct", "max_drawdown_pct", "sharpe", "round_trips")
_SCAN_PARAMS = {"fast_window": 2, "slow_window": 5, "atr_window": 2}


def _multitimeframe_fixture() -> tuple[ScanData, dict[str, list[Bar]], list[Bar]]:
    """15m/day 两个信号周期 × 5m 执行；两周期走势相反，结果必须可区分。"""
    # 15m 先跌后涨（金叉做多）；day 先涨后跌（死叉做空）。若候选混用
    # 对方历史，均线交叉点/持仓方向都会改变，指标不再与单周期扫描一致。
    closes_15m = [
        Decimal("3400") - Decimal("2") * index for index in range(20)
    ] + [Decimal("3360") + Decimal("2") * (index + 1) for index in range(40)]
    closes_day = [
        Decimal("3600") + Decimal("10") * index for index in range(5)
    ] + [Decimal("3640") - Decimal("10") * (index + 1) for index in range(5)]
    signal_15m = _bars_from_closes("15m", datetime(2026, 1, 5, 9, 0), closes_15m)
    signal_day = _bars_from_closes("day", datetime(2026, 1, 5, 9, 0), closes_day)
    execution = _make_bars(
        "5m", datetime(2026, 1, 5, 9, 0), 2880, Decimal("3400"), Decimal("0.05")
    )
    data = ScanData(
        signal_bars={("rb", 15): signal_15m, ("rb", 1440): signal_day},
        execution_bars={"rb": execution},
        instruments={"rb": _instrument()},
        roll_book=RollBook({}),
    )
    return data, {"15m": signal_15m, "day": signal_day}, execution


def _bars_from_closes(
    interval: str, start: datetime, closes: list[Decimal]
) -> list[Bar]:
    minutes = 1440 if interval == "day" else int(interval.removesuffix("m"))
    bars: list[Bar] = []
    previous = closes[0]
    moment = start
    for close in closes:
        bars.append(
            Bar(
                symbol="rb",
                interval_minutes=minutes,
                ts=moment,
                open=Price(previous),
                high=Price(max(previous, close) + Decimal("2")),
                low=Price(min(previous, close) - Decimal("2")),
                close=Price(close),
                volume=Quantity(Decimal("100")),
                open_interest=Quantity(ZERO),
                contract="rb9999",
            )
        )
        previous = close
        moment = moment + timedelta(minutes=minutes)
    return bars



def _scan_request(intervals: list[str]) -> dict[str, Any]:
    return _raw(
        signal_intervals=intervals,
        execution_interval="5m",
        params=dict(_SCAN_PARAMS),
        grid={"fast_window": [_SCAN_PARAMS["fast_window"]]},
    )


def test_multitimeframe_candidates_match_single_interval_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """每个候选结果与同周期单周期扫描逐值一致（候选信号序列隔离）。

    若 ``_execute_candidate`` 误把全部 ``signal_bars`` 传给引擎，15m/day
    历史会混合，指标将与单周期扫描不同；引擎入参 spy 同时断言只含本周期。
    """
    data, series, execution_bars = _multitimeframe_fixture()
    single_rows: dict[str, dict[str, Any]] = {}
    for interval, bars in series.items():
        single_plan = normalize_scan(_scan_request([interval]))
        single_data = ScanData(
            signal_bars={("rb", scan_service._interval_minutes(interval)): bars},
            execution_bars={"rb": execution_bars},
            instruments={"rb": _instrument()},
            roll_book=RollBook({}),
        )
        single = scan_candidates(single_plan, single_data, legacy_cost_model())
        assert len(single.results) == 1
        single_rows[interval] = single.results[0]

    received: list[tuple[tuple[str, int], ...]] = []
    original_engine = scan_service.MultiPeriodBacktestEngine

    class _SpyEngine(original_engine):  # type: ignore[misc, valid-type]
        def __init__(
            self,
            runtime: Any,
            signal_bars: Any,
            execution_bars: Any,
            **kwargs: Any,
        ) -> None:
            received.append(tuple(sorted(signal_bars)))
            super().__init__(runtime, signal_bars, execution_bars, **kwargs)

    monkeypatch.setattr(scan_service, "MultiPeriodBacktestEngine", _SpyEngine)
    plan = normalize_scan(_scan_request(["15m", "day"]))
    execution = scan_candidates(plan, data, legacy_cost_model())

    # 候选按分钟升序线性执行；每个候选只看到自己的信号周期。
    assert received == [(("rb", 15),), (("rb", 1440),)]
    rows = {row["signal_interval"]: row for row in execution.results}
    assert set(rows) == set(single_rows)
    for interval, single_row in single_rows.items():
        row = rows[interval]
        for key in _METRIC_KEYS:
            assert row[key] == single_row[key], (
                interval,
                key,
                row[key],
                single_row[key],
            )


def test_multitimeframe_candidates_are_distinguishable() -> None:
    """15m/day 两个候选各自独立出结果，指标不相同（不是同一份历史）。"""
    data, _series, _execution_bars = _multitimeframe_fixture()
    plan = normalize_scan(_scan_request(["15m", "day"]))
    execution = scan_candidates(plan, data, legacy_cost_model())
    rows = {row["signal_interval"]: row for row in execution.results}
    assert set(rows) == {"15m", "day"}
    metrics_15m = tuple(rows["15m"][key] for key in _METRIC_KEYS)
    metrics_day = tuple(rows["day"][key] for key in _METRIC_KEYS)
    assert metrics_15m != metrics_day



def _bar(minutes: int, ts: datetime) -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=minutes,
        ts=ts,
        open=Price(Decimal("3400")),
        high=Price(Decimal("3410")),
        low=Price(Decimal("3390")),
        close=Price(Decimal("3400")),
        volume=Quantity(Decimal("100")),
        contract="rb9999",
    )


def _make_bars(
    interval: str,
    start: datetime,
    count: int,
    price: Decimal,
    step: Decimal,
) -> list[Bar]:
    minutes = 1440 if interval == "day" else int(interval.removesuffix("m"))
    bars: list[Bar] = []
    previous = price
    moment = start
    for index in range(count):
        close = price + step * index
        bars.append(
            Bar(
                symbol="rb",
                interval_minutes=minutes,
                ts=moment,
                open=Price(previous),
                high=Price(max(previous, close) + Decimal("2")),
                low=Price(min(previous, close) - Decimal("2")),
                close=Price(close),
                volume=Quantity(Decimal("100")),
                open_interest=Quantity(ZERO),
                contract="rb9999",
            )
        )
        previous = close
        moment = moment + timedelta(minutes=minutes)
    return bars


def _instrument() -> Any:
    from futures_trading.common.instrument_registry import get_instrument

    return get_instrument("rb")
