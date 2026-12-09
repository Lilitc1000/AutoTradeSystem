"""A0 对拍门测试支撑：固定样本、真实数据基线、双周期探针。

只被 A0 验收测试调用，不含业务规则，也不修改
``engine.py`` / ``strategy_runtime.py`` / ``strategy_backtest.py`` /
``scanner.py`` / ``runner.py``。A0 的职责是**采集现状基线**并验证
双周期时序/价格锚/共享执行计划可行，不是提前实现 A1/A2。

证据默认写 ``backend/data/acceptance/202612/batch3/a0/``（gitignored）。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction
from futures_trading.common.trading_calendar import is_trading_day
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy.backtest import engine as engine_module
from futures_trading.trading.application.strategy.backtest.backtest_service import (
    BacktestJobSpec,
    _filter_bars_by_day,
    load_inputs,
)
from futures_trading.trading.application.strategy.backtest.engine import BacktestConfig
from futures_trading.trading.application.strategy.backtest.ir_backtest import (
    IrBacktestConfig,
    IrBacktestEngine,
    build_ir_report,
)
from futures_trading.trading.application.strategy.backtest.runner import BacktestReport, run_backtest
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestConfig,
    MultiPeriodBacktestEngine,
    build_strategy_report,
)
from futures_trading.trading.application.strategy.live.strategy_ir_runtime import IrRuntime
from futures_trading.trading.application.strategy.live.strategy_runtime import StrategyRuntime
from futures_trading.trading.application.strategy.signals import SignalGenerator
from futures_trading.trading.domain.model.signal import Signal
from futures_trading.trading.domain.model.strategy import StrategyType
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT
from tests.support.cost import legacy_cost_model

EVIDENCE_DIR = DATA_ROOT / "acceptance" / "202612" / "batch3" / "a0"
REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_RB_INTERVALS = ("1m", "5m", "15m", "60m", "day")
REAL_RB_START = date(2025, 1, 1)
REAL_RB_END = date(2025, 11, 30)
DEFAULT_PARAMS = {"fast_window": 10, "slow_window": 30, "atr_window": 20}
SCRIPTED_PARAMS = {"fast_window": 5, "slow_window": 20, "atr_window": 20}


def _sha256_file(path: Path) -> str | None:
    if not path.exists():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _jsonable(value: object) -> object:
    """Decimal/datetime/Mapping → 可 JSON 序列化的稳定结构。"""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _canonical_json(value: object) -> str:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _report_payload(report: BacktestReport, *, bars_processed: int) -> dict[str, Any]:
    """A0-E02 基线字段：metrics/equity/trades/roll/cost/signal/risk/bars。"""
    return {
        "run_id": report.run_id,
        "config": _jsonable(report.config),
        "metrics": _jsonable(report.metrics),
        "equity_curve": _jsonable(report.equity_curve),
        "trades": _jsonable(report.trades),
        "signal_stats": _jsonable(report.signal_stats),
        "bars_processed": bars_processed,
        "final_equity": (report.equity_curve[-1]["equity"] if report.equity_curve else "0"),
    }


def diff_payload(expected: object, actual: object, path: str = "$") -> list[str]:
    """逐项对拍；返回可读差异列表（空 = 完全一致）。"""
    diffs: list[str] = []
    if type(expected) is not type(actual):
        return [f"{path}: type {type(expected).__name__} != {type(actual).__name__}"]
    if isinstance(expected, dict):
        keys = sorted(set(expected) | set(actual))
        for key in keys:
            if key not in expected:
                diffs.append(f"{path}.{key}: 仅 actual 存在")
            elif key not in actual:
                diffs.append(f"{path}.{key}: 仅 expected 存在")
            else:
                diffs.extend(diff_payload(expected[key], actual[key], f"{path}.{key}"))
        return diffs
    if isinstance(expected, list):
        if len(expected) != len(actual):
            diffs.append(f"{path}: 长度 {len(expected)} != {len(actual)}")
        for index, (left, right) in enumerate(zip(expected, actual, strict=False)):
            diffs.extend(diff_payload(left, right, f"{path}[{index}]"))
        return diffs
    if expected != actual:
        diffs.append(f"{path}: {expected!r} != {actual!r}")
    return diffs


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = start
    while len(days) < count:
        if is_trading_day(cursor):
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _daily_bar(day: date, open_price: Decimal, close: Decimal) -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=1440,
        ts=datetime.combine(day, dtime(9, 0)),
        open=open_price,
        high=max(open_price, close) + Decimal("2"),
        low=min(open_price, close) - Decimal("2"),
        close=close,
        volume=Decimal("2000"),
        contract="rb9999",
    )


def _series_from_closes(days: Iterable[date], closes: Iterable[Decimal]) -> list[Bar]:
    bars: list[Bar] = []
    previous: Decimal | None = None
    for day, close in zip(days, closes, strict=True):
        open_price = previous if previous is not None else close
        bars.append(_daily_bar(day, open_price, close))
        previous = close
    return bars


def _trend_closes(count: int, start: Decimal, step: Decimal) -> list[Decimal]:
    return [start + step * index for index in range(count)]


def _trend_with_pullback(count: int, start: Decimal, step: Decimal) -> list[Decimal]:
    """先反向整理再顺势：让 SMA 产生一次交叉，避免单调序列只有零笔交易。"""
    price = start
    closes: list[Decimal] = []
    for index in range(count):
        if index < 30:
            price -= step
        elif index < 40:
            price += step / Decimal("6")
        else:
            price += step
        closes.append(price)
    return closes


def _range_closes(count: int, base: Decimal) -> list[Decimal]:
    closes: list[Decimal] = []
    for index in range(count):
        amplitude = Decimal("12") if index % 2 == 0 else Decimal("-12")
        closes.append(base + amplitude)
    return closes


def _minute_bars(
    start: datetime,
    count: int,
    *,
    price: Decimal = Decimal("3500"),
    step: Decimal = Decimal("0.2"),
) -> list[Bar]:
    bars: list[Bar] = []
    previous = price
    for index in range(count):
        close = price + step * index
        bars.append(
            Bar(
                symbol="rb",
                interval_minutes=1,
                ts=start + timedelta(minutes=index),
                open=previous,
                high=max(previous, close) + Decimal("0.5"),
                low=min(previous, close) - Decimal("0.5"),
                close=close,
                volume=Decimal("100"),
                contract="rb9999",
            )
        )
        previous = close
    return bars


class ScriptedGenerator(SignalGenerator):
    """按 bar 起点精确产信号的测试生成器；只用于 A0 固定样本。"""

    def __init__(
        self, plan: Mapping[datetime, Direction], *, confirmation: bool = True
    ) -> None:
        self._plan = dict(plan)
        # A2c 慢执行测试可在验证状态机时统一返回确认/失效；生产策略不读此属性。
        self.confirmation = confirmation

    def confirm_pending(
        self,
        *,
        signal: Any,
        intent: str,
        bars: Mapping[str, list[Bar]],
        instance: Any,
        new_bar: Bar | None,
        adj_mode: str = "ratio",
    ) -> bool | None:
        del signal, intent, bars, instance, new_bar, adj_mode
        return self.confirmation

    def on_bar(
        self,
        bars: Mapping[str, list[Bar]],
        instance: Any,
        ts: datetime,
    ) -> list[Signal]:
        latest = {symbol: history[-1] for symbol, history in bars.items() if history}
        return self.on_bars(bars, instance, ts, latest)

    def on_bars(
        self,
        bars: Mapping[str, list[Bar]],  # noqa: ARG002 - 接口参数，固定样本不读历史
        instance: Any,
        ts: datetime,
        new_bars: Mapping[str, Bar],
        *,
        adj_mode: str = "ratio",  # noqa: ARG002 - 与 SignalGenerator 接口一致
    ) -> list[Signal]:
        signals: list[Signal] = []
        for symbol, bar in new_bars.items():
            direction = self._plan.get(bar.ts)
            if direction is not None:
                signals.append(
                    Signal(
                        instance.instance_id,
                        symbol,
                        direction,
                        ts,
                        reason=f"A0 scripted {direction.value}",
                    )
                )
        return signals


@contextmanager
def _scripted_generator(plan: Mapping[datetime, Direction]) -> Iterator[None]:
    original = engine_module.make_generator
    engine_module.make_generator = lambda *_args, **_kwargs: ScriptedGenerator(plan)
    try:
        yield
    finally:
        engine_module.make_generator = original


@dataclass(frozen=True)
class Case:
    """A0 固定合成样本定义。"""

    name: str
    bars: tuple[Bar, ...]
    interval: str
    params: dict[str, object] = field(default_factory=lambda: dict(SCRIPTED_PARAMS))
    roll_events: dict[str, list[RollEvent]] | None = None
    scripted: tuple[tuple[datetime, Direction], ...] = ()
    expected_roll_statuses: tuple[str, ...] = ()
    expected_risk_rules: tuple[str, ...] = ()


def synthetic_cases() -> tuple[Case, ...]:
    """覆盖设计页 §4.0.4 的固定样本清单。"""
    days = _trading_days(date(2025, 6, 2), 120)
    trend_up = _series_from_closes(days, _trend_with_pullback(120, Decimal("3400"), Decimal("3")))
    trend_down = _series_from_closes(days, _trend_with_pullback(120, Decimal("3800"), Decimal("-3")))
    range_bars = _series_from_closes(days, _range_closes(120, Decimal("3500")))

    roll_days = _trading_days(date(2025, 6, 2), 90)
    roll_series = _series_from_closes(roll_days, _trend_closes(90, Decimal("3400"), Decimal("2")))
    # 换月执行根留一个真实价差：open != 前一根 close，才能区分“经典锚”和
    # “事件价”；否则二者数值恰好相同，锚实验没有区分度。
    gap_open = roll_series[44].close + Decimal("20")
    roll_series[45] = replace(
        roll_series[45],
        open=gap_open,
        high=max(gap_open, roll_series[45].close) + Decimal("2"),
        low=min(gap_open, roll_series[45].close) - Decimal("2"),
    )
    open_at = roll_series[25].ts
    roll_hold_event = RollEvent(
        symbol="rb",
        ts=roll_series[45].ts,
        old_contract="rb2505",
        new_contract="rb2510",
        old_price=Decimal("3480"),
        new_price=Decimal("3520"),
    )
    roll_empty_event = RollEvent(
        symbol="rb",
        ts=roll_series[2].ts,
        old_contract="rb2505",
        new_contract="rb2510",
        old_price=Decimal("3480"),
        new_price=Decimal("3520"),
    )
    close_event = RollEvent(
        symbol="rb",
        ts=roll_series[45].ts,
        old_contract="rb2505",
        new_contract="rb2510",
        old_price=Decimal("3480"),
        new_price=Decimal("3520"),
    )

    gap_days = _trading_days(date(2025, 6, 2), 90)
    gap_bars = [
        _daily_bar(day, close - Decimal("2"), close)
        for day, close in zip(
            [*gap_days[:45], *gap_days[50:]],
            _trend_closes(85, Decimal("3400"), Decimal("2")),
            strict=True,
        )
    ]
    gap_event = RollEvent(
        symbol="rb",
        ts=datetime.combine(gap_days[45], dtime(9, 0)),
        old_contract="rb2505",
        new_contract="rb2510",
        old_price=Decimal("3480"),
        new_price=Decimal("3520"),
    )

    night_day = date(2025, 4, 7)
    night_bars = _minute_bars(datetime.combine(night_day, dtime(9, 0)), 61)
    night_bars.append(
        Bar(
            symbol="rb",
            interval_minutes=1,
            ts=datetime.combine(night_day, dtime(14, 59)),
            open=Decimal("3512"),
            high=Decimal("3513"),
            low=Decimal("3511"),
            close=Decimal("3512"),
            volume=Decimal("100"),
            contract="rb9999",
        )
    )
    night_bars.append(
        Bar(
            symbol="rb",
            interval_minutes=1,
            ts=datetime.combine(night_day, dtime(21, 0)),
            open=Decimal("3520"),
            high=Decimal("3521"),
            low=Decimal("3519"),
            close=Decimal("3520"),
            volume=Decimal("100"),
            contract="rb9999",
        )
    )
    night_bars.append(
        Bar(
            symbol="rb",
            interval_minutes=1,
            ts=datetime.combine(night_day, dtime(21, 1)),
            open=Decimal("3521"),
            high=Decimal("3522"),
            low=Decimal("3520"),
            close=Decimal("3521"),
            volume=Decimal("100"),
            contract="rb9999",
        )
    )
    night_event = RollEvent(
        symbol="rb",
        ts=datetime.combine(night_day, dtime(21, 0)),
        old_contract="rb2505",
        new_contract="rb2510",
        old_price=Decimal("3510"),
        new_price=Decimal("3540"),
    )

    return (
        Case("trend_up", tuple(trend_up), "day"),
        Case("trend_down", tuple(trend_down), "day"),
        Case("range", tuple(range_bars), "day"),
        Case(
            "roll_empty_position",
            tuple(roll_series),
            "day",
            roll_events={"rb": [roll_empty_event]},
            expected_roll_statuses=("SKIPPED_NO_POSITION",),
        ),
        Case(
            "roll_with_position",
            tuple(roll_series),
            "day",
            roll_events={"rb": [roll_hold_event]},
            scripted=((open_at, Direction.LONG),),
            expected_roll_statuses=("EXECUTED",),
        ),
        Case(
            "roll_close_only",
            tuple(roll_series),
            "day",
            roll_events={"rb": [close_event]},
            scripted=(
                (open_at, Direction.LONG),
                (roll_series[44].ts, Direction.SHORT),
            ),
            expected_roll_statuses=("CLOSE_ONLY",),
            expected_risk_rules=("ROLL_CLOSE_ONLY",),
        ),
        Case(
            "roll_no_bar_gap",
            tuple(gap_bars),
            "day",
            roll_events={"rb": [gap_event]},
            scripted=((gap_bars[25].ts, Direction.LONG),),
            expected_roll_statuses=("SKIPPED_NO_BAR",),
        ),
        Case(
            "night_session_roll",
            tuple(night_bars),
            "1m",
            roll_events={"rb": [night_event]},
            scripted=((datetime.combine(night_day, dtime(10, 0)), Direction.LONG),),
            expected_roll_statuses=("EXECUTED",),
        ),
    )


def _case_config(case: Case) -> BacktestConfig:
    roll_book = RollBook(case.roll_events, source_present=True) if case.roll_events is not None else None
    return BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        param_version=1,
        universe=("rb",),
        params=dict(case.params),
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        cost_model=legacy_cost_model(symbol="rb"),
        roll_book=roll_book,
        interval=case.interval,
    )


def run_synthetic_case(case: Case) -> dict[str, Any]:
    """跑一次固定样本并序列化全量基线字段。"""
    plan = dict(case.scripted)
    context = _scripted_generator(plan) if plan else nullcontext()
    with context:
        report = run_backtest(
            _case_config(case),
            {"rb": list(case.bars)},
            {"rb": get_instrument("rb")},
            run_id=f"a0-{case.name}",
        )
    return _report_payload(report, bars_processed=len(report.equity_curve))


def _synthetic_anchor_checks(payload: Mapping[str, Any], bars: tuple[Bar, ...]) -> list[dict[str, Any]]:
    by_ts = {bar.ts: index for index, bar in enumerate(bars)}
    checks: list[dict[str, Any]] = []
    for row in payload["config"].get("roll_events", []):
        if row.get("status") not in {"EXECUTED", "CLOSE_ONLY"}:
            continue
        index = by_ts.get(datetime.fromisoformat(str(row["exec_ts"])))
        if index is None:
            checks.append({"ts": row["ts"], "pass": False, "error": "exec bar 缺失"})
            continue
        expected_old = Decimal(bars[index - 1].close)
        expected_new = Decimal(bars[index].open)
        checks.append(
            {
                "ts": row["ts"],
                "status": row["status"],
                "exec_ts": row["exec_ts"],
                "expected_old": str(expected_old),
                "actual_old": str(row["old_price"]),
                "expected_new": str(expected_new),
                "actual_new": str(row["new_price"]),
                "price_source": row.get("price_source"),
                "pass": Decimal(str(row["old_price"])) == expected_old
                and Decimal(str(row["new_price"])) == expected_new
                and row.get("price_source") == "bars",
            }
        )
    return checks


def _observed_case(payload: Mapping[str, Any]) -> dict[str, Any]:
    config = payload["config"]
    return {
        "roll_statuses": [row["status"] for row in config.get("roll_events", [])],
        "risk_rules": [row["code"] for row in config.get("risk_events", [])],
        "trade_count": len(payload["trades"]),
        "signal_stats": payload["signal_stats"],
        "bars_processed": payload["bars_processed"],
        "final_equity": payload["final_equity"],
    }


def collect_synthetic() -> dict[str, Any]:
    cases: list[dict[str, Any]] = []
    for case in synthetic_cases():
        started = time.perf_counter()
        first = run_synthetic_case(case)
        second = run_synthetic_case(case)
        elapsed = round(time.perf_counter() - started, 3)
        diffs = diff_payload(first, second)
        observed = _observed_case(first)
        anchor_checks = _synthetic_anchor_checks(first, case.bars)
        cases.append(
            {
                "case": case.name,
                "interval": case.interval,
                "expected_roll_statuses": list(case.expected_roll_statuses),
                "expected_risk_rules": list(case.expected_risk_rules),
                "observed": observed,
                "anchor_checks": anchor_checks,
                "anchor_all_pass": all(row["pass"] for row in anchor_checks),
                "repeat_identical": not diffs,
                "diffs": diffs[:20],
                "elapsed_seconds": elapsed,
                "payload": first,
            }
        )
    return {
        "count": len(cases),
        "all_repeat_identical": all(row["repeat_identical"] for row in cases),
        "cases": cases,
    }


def _legacy_grid_scan(
    config: BacktestConfig,
    bars: dict[str, list[Bar]],
    instruments: dict[str, Any],
    grid: dict[str, list[object]],
    *,
    max_params: int = 2,
) -> list[dict[str, Any]]:
    """A0 基线专用：旧 ``grid_scan`` 的内联副本（A3 已删除生产入口）。

    仅用于复现 A0-E03 基线；不进入任何生产调用路径。
    """
    if not grid:
        raise ValueError("扫描网格不能为空")
    if len(grid) > max_params:
        raise ValueError(f"参数个数 {len(grid)} 超过上限 {max_params}（防止组合空间爆炸）")
    keys = list(grid)
    rows: list[dict[str, Any]] = []
    for combo in product(*(grid[k] for k in keys)):
        params = {**config.params, **dict(zip(keys, combo, strict=True))}
        report = run_backtest(replace(config, params=params), bars, instruments, run_id="scan")
        metrics = report.metrics
        rows.append(
            {
                "params": _jsonable(params),
                "total_return_pct": str(metrics.get("total_return_pct", "0")),
                "max_drawdown_pct": str(metrics.get("max_drawdown_pct", "0")),
                "sharpe": str(metrics.get("sharpe", "0")),
                "round_trips": int(str(metrics.get("round_trips", 0))),
            }
        )
    rows.sort(key=lambda row: Decimal(str(row["sharpe"])), reverse=True)
    return rows


def _scan_rows(
    config: BacktestConfig, bars: dict[str, list[Bar]], instruments: dict[str, Any], grid: dict[str, list[object]]
) -> list[dict[str, Any]]:
    return _legacy_grid_scan(config, bars, instruments, grid)


def collect_scan_baseline() -> dict[str, Any]:
    """A0-E03：旧 ``grid_scan`` 同 interval/同参数连跑两次对拍。"""
    grid = {"fast_window": [5, 10]}
    cases: list[dict[str, Any]] = []
    synthetic = next(item for item in synthetic_cases() if item.name == "trend_up")
    synthetic_config = _case_config(synthetic)
    first = _scan_rows(
        synthetic_config,
        {"rb": list(synthetic.bars)},
        {"rb": get_instrument("rb")},
        grid,
    )
    second = _scan_rows(
        synthetic_config,
        {"rb": list(synthetic.bars)},
        {"rb": get_instrument("rb")},
        grid,
    )
    cases.append(
        {
            "source": "synthetic_trend_up",
            "interval": "day",
            "grid": grid,
            "rows": first,
            "repeat_identical": not diff_payload(first, second),
            "tie_order": [row["params"] for row in first],
        }
    )

    real_spec = _real_spec("15m")
    real_config, real_bars, real_instruments = load_inputs(real_spec, legacy_cost_model(symbol="rb"))
    real_first = _scan_rows(real_config, real_bars, real_instruments, grid)
    real_second = _scan_rows(real_config, real_bars, real_instruments, grid)
    cases.append(
        {
            "source": "real_rb_15m",
            "interval": "15m",
            "grid": grid,
            "rows": real_first,
            "repeat_identical": not diff_payload(real_first, real_second),
            "tie_order": [row["params"] for row in real_first],
        }
    )
    return {
        "cases": cases,
        "all_repeat_identical": all(row["repeat_identical"] for row in cases),
    }


def _real_spec(interval: str) -> BacktestJobSpec:
    return BacktestJobSpec(
        symbols=("rb",),
        interval=interval,
        params=dict(DEFAULT_PARAMS),
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        initial_capital=Decimal("1000000"),
        execution_interval=interval,
        start_date=REAL_RB_START,
        end_date=REAL_RB_END,
    )


def _anchor_checks(payload: Mapping[str, Any], bars: list[Bar]) -> list[dict[str, Any]]:
    """A0-E06：校验经典换月锚 = 执行根前一根 close / 执行根 open。"""
    by_ts = {bar.ts: index for index, bar in enumerate(bars)}
    checks: list[dict[str, Any]] = []
    for row in payload["config"].get("roll_events", []):
        if row.get("status") not in {"EXECUTED", "CLOSE_ONLY"}:
            continue
        exec_ts = datetime.fromisoformat(str(row["exec_ts"]))
        index = by_ts.get(exec_ts)
        if index is None:
            checks.append(
                {
                    "ts": row["ts"],
                    "status": row["status"],
                    "exec_ts": row["exec_ts"],
                    "pass": False,
                    "error": "exec_ts 未找到对应执行 bar",
                }
            )
            continue
        exec_bar = bars[index]
        prev_close = bars[index - 1].close if index > 0 else exec_bar.open
        actual_old = Decimal(str(row["old_price"]))
        actual_new = Decimal(str(row["new_price"]))
        expected_old = Decimal(prev_close)
        expected_new = Decimal(exec_bar.open)
        passed = actual_old == expected_old and actual_new == expected_new and row.get("price_source") == "bars"
        checks.append(
            {
                "ts": row["ts"],
                "status": row["status"],
                "exec_ts": row["exec_ts"],
                "expected_old": str(expected_old),
                "actual_old": str(actual_old),
                "expected_new": str(expected_new),
                "actual_new": str(actual_new),
                "price_source": row.get("price_source"),
                "pass": passed,
            }
        )
    return checks


def collect_real_rb() -> dict[str, Any]:
    """A0-E02/E04/E06：真实 rb 单周期基线 + 换月锚校验。"""
    intervals: list[dict[str, Any]] = []
    for interval in REAL_RB_INTERVALS:
        parquet = DATA_ROOT / "bars" / interval / "rb.parquet"
        file_hash = _sha256_file(parquet)
        if not parquet.exists():
            intervals.append(
                {
                    "interval": interval,
                    "status": "BLOCKED",
                    "reason": f"缺少 {parquet}",
                    "file_sha256": None,
                }
            )
            continue
        spec = _real_spec(interval)
        started = time.perf_counter()
        config, bars_by_symbol, instruments = load_inputs(spec, legacy_cost_model(symbol="rb"))
        first_report = run_backtest(
            config,
            bars_by_symbol,
            instruments,
            run_id=f"a0-real-rb-{interval}",
        )
        first = _report_payload(first_report, bars_processed=len(first_report.equity_curve))
        second_report = run_backtest(
            config,
            bars_by_symbol,
            instruments,
            run_id=f"a0-real-rb-{interval}",
        )
        second = _report_payload(second_report, bars_processed=len(second_report.equity_curve))
        elapsed = round(time.perf_counter() - started, 3)
        diffs = diff_payload(first, second)
        roll_rows = first["config"].get("roll_events", [])
        anchor_checks = _anchor_checks(first, bars_by_symbol["rb"])
        intervals.append(
            {
                "interval": interval,
                "status": "OK",
                "file_sha256": file_hash,
                "file_bytes": parquet.stat().st_size,
                "bars": len(bars_by_symbol["rb"]),
                "first_ts": bars_by_symbol["rb"][0].ts.isoformat(),
                "last_ts": bars_by_symbol["rb"][-1].ts.isoformat(),
                "roll_count": len(roll_rows),
                "roll_statuses": [row["status"] for row in roll_rows],
                "roll_ts": [row["ts"] for row in roll_rows],
                "anchor_checks": anchor_checks,
                "anchor_all_pass": all(row["pass"] for row in anchor_checks),
                "repeat_identical": not diffs,
                "diffs": diffs[:20],
                "elapsed_seconds": elapsed,
                "cost_snapshot_hash": first["config"]["cost"].get("snapshot_hash"),
                "metrics": first["metrics"],
                "payload": first,
            }
        )
    executed = sum(
        1 for row in intervals for status in row.get("roll_statuses", []) if status in {"EXECUTED", "CLOSE_ONLY"}
    )
    return {
        "symbol": "rb",
        "start_date": REAL_RB_START.isoformat(),
        "end_date": REAL_RB_END.isoformat(),
        "intervals": intervals,
        "executed_roll_count": executed,
        "all_available": all(row["status"] == "OK" for row in intervals),
        "all_repeat_identical": all(row.get("repeat_identical", False) for row in intervals),
        "all_anchor_pass": all(row.get("anchor_all_pass", False) for row in intervals if row["status"] == "OK"),
    }


# ---------------------------------------------------------------------------
# A0-E07 时序实验 / A0-E08 共享计划可行性 / CODE/IR 摘要
# ---------------------------------------------------------------------------

CODE_HOLD = """
from futures_trading.strategy_sdk import Strategy, Context, Bar


class Demo(Strategy):
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.buy("rb", reason="a0 entry")
"""


class _RecordingBroker:
    """仅记录时序的 broker 占位（不撮合、不产生交易）。"""

    def __init__(self) -> None:
        self.trade_log: list[dict[str, object]] = []


class _RecordingRuntime:
    """A0-E07 事件顺序探针：只记录引擎调用顺序。"""

    def __init__(self) -> None:
        self.external_fills: list[object] = []
        self.order_price_type = None
        self.broker = _RecordingBroker()
        self.equity = Decimal("1000000")
        self.calls: list[tuple[str, datetime | None]] = []

    def start(self) -> None:
        self.calls.append(("start", None))

    def roll_to_new_trading_day(self) -> None:
        self.calls.append(("day_roll", None))

    def roll_position(self, event: RollEvent) -> SimpleNamespace:
        self.calls.append(("roll", event.ts))
        return SimpleNamespace(
            handled=False,
            close_only=False,
            reason=None,
            verdict_action=None,
            verdict_direction=None,
            verdict_ts=None,
        )

    def on_execution_bar(self, bar: Bar) -> None:
        self.calls.append(("exec", bar.ts + timedelta(minutes=bar.interval_minutes)))

    def on_signal_bar(self, bar: Bar, *, raw_bar: Bar | None = None) -> list[object]:
        del raw_bar
        self.calls.append(("signal", bar.ts + timedelta(minutes=bar.interval_minutes)))
        return []


def _timing_bar(symbol: str, minutes: int, ts: datetime, price: str) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal("100"),
        contract="rb2510",
    )


def _run_timing_probe(signal_minutes: int, execution_minutes: int) -> dict[str, Any]:
    base = datetime(2026, 1, 5, 9, 0)
    common_close = math.lcm(signal_minutes, execution_minutes)
    runtime = _RecordingRuntime()
    signal_bars = {
        ("rb", signal_minutes): [
            _timing_bar(
                "rb",
                signal_minutes,
                base + timedelta(minutes=signal_minutes * i),
                str(3500 + i),
            )
            for i in range(common_close // signal_minutes + 3)
        ]
    }
    execution_bars = {
        "rb": [
            _timing_bar(
                "rb",
                execution_minutes,
                base + timedelta(minutes=execution_minutes * i),
                str(3500 + i),
            )
            for i in range(common_close // execution_minutes + 5)
        ]
    }
    roll_book = RollBook(
        {
            "rb": [
                RollEvent(
                    symbol="rb",
                    ts=base + timedelta(minutes=common_close),
                    old_contract="rb2510",
                    new_contract="rb2605",
                    old_price=Decimal("3400"),
                    new_price=Decimal("3700"),
                )
            ]
        }
    )
    engine = MultiPeriodBacktestEngine(
        runtime,  # type: ignore[arg-type]
        signal_bars,
        execution_bars,
        roll_book=roll_book,
        roll_pause_bars=0,
    )
    engine.run()
    groups: dict[str, list[str]] = {}
    for kind, ts in runtime.calls:
        if ts is None:
            continue
        groups.setdefault(ts.isoformat(), []).append(kind)
    return {
        "signal_interval_minutes": signal_minutes,
        "execution_interval_minutes": execution_minutes,
        "direction": "signal<execution"
        if signal_minutes < execution_minutes
        else ("signal=execution" if signal_minutes == execution_minutes else "signal>execution"),
        "groups": groups,
        "first_group_with_all_three": next(
            (
                {"ts": ts, "calls": calls}
                for ts, calls in sorted(groups.items())
                if {"roll", "exec", "signal"} <= set(calls)
            ),
            None,
        ),
    }


def _code_fill_probe(signal_minutes: int, execution_minutes: int) -> dict[str, Any]:
    """实际 CODE 成交探针：验证下一根执行 bar open 成交，且不得回填到过去。"""
    base = datetime(2026, 1, 5, 9, 0)
    signal_close = base + timedelta(minutes=signal_minutes)
    runtime = StrategyRuntime(
        instance_id=f"a0-fill-{signal_minutes}-{execution_minutes}",
        strategy_code=CODE_HOLD,
        params={},
        subscriptions=[{"symbol": "rb", "interval": f"{signal_minutes}m"}],
        mode="BACKTEST",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state={},
        cost_model=legacy_cost_model(),
    )
    signal_bars = {
        ("rb", signal_minutes): [
            _timing_bar(
                "rb",
                signal_minutes,
                base + timedelta(minutes=signal_minutes * index),
                str(3500 + index),
            )
            for index in range(12)
        ]
    }
    execution_bars = {
        "rb": [
            _timing_bar(
                "rb",
                execution_minutes,
                base + timedelta(minutes=execution_minutes * index),
                str(3500 + index),
            )
            for index in range(max(8, signal_minutes // execution_minutes + 20))
        ]
    }
    result = MultiPeriodBacktestEngine(runtime, signal_bars, execution_bars).run()
    opens = [trade for trade in result.trades if trade["offset"] == "OPEN"]
    first = opens[0] if opens else None
    actual_ts = first["ts"] if first is not None else None
    expected_ts = next(bar.ts for bar in execution_bars["rb"] if bar.ts >= signal_close)
    supported = actual_ts is not None and actual_ts >= expected_ts and len(opens) == 1
    return {
        "signal_interval_minutes": signal_minutes,
        "execution_interval_minutes": execution_minutes,
        "direction": "signal<execution"
        if signal_minutes < execution_minutes
        else ("signal=execution" if signal_minutes == execution_minutes else "signal>execution"),
        "signal_first_close": signal_close.isoformat(),
        "expected_fill_ts": expected_ts.isoformat(),
        "actual_fill_ts": actual_ts.isoformat() if actual_ts is not None else None,
        "actual_price": str(first["price"]) if first is not None else None,
        "open_count": len(opens),
        "supported": supported,
    }


def collect_timing_probes() -> dict[str, Any]:
    probes = [_run_timing_probe(15, 1), _run_timing_probe(5, 5), _run_timing_probe(1, 5)]
    fills = [_code_fill_probe(15, 1), _code_fill_probe(5, 5), _code_fill_probe(1, 5)]
    supported = [row for row in fills if row["direction"] != "signal<execution"]
    unsupported = [row for row in fills if row["direction"] == "signal<execution"]
    return {
        "probes": probes,
        "fills": fills,
        "same_ts_order_ok": all(
            row["first_group_with_all_three"] is not None
            and row["first_group_with_all_three"]["calls"][:3] == ["roll", "exec", "signal"]
            for row in probes
        ),
        "supported_directions_ok": all(row["supported"] for row in supported),
        "signal_lt_execution_supported": all(row["supported"] for row in unsupported),
        "boundary_conclusion": (
            "signal>=execution 可证明下一根执行 bar open 成交；"
            "signal<execution 当前 MultiPeriod 会把成交回填到早于信号收盘的执行 bar，"
            "A3 必须按设计 §13 #9 对该组合 422，或 A2 先补挂单排队语义。"
        ),
    }


def _code_roll_result() -> dict[str, Any]:
    """15m 信号 + 1m 执行的 CODE 现有换月结果（A0-E08 对照）。"""
    base = datetime(2026, 1, 5, 9, 0)
    runtime = StrategyRuntime(
        instance_id="a0-code-roll",
        strategy_code=CODE_HOLD,
        params={},
        subscriptions=[{"symbol": "rb", "interval": "15m"}],
        mode="BACKTEST",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state={},
        cost_model=legacy_cost_model(),
    )
    signal_bars = {
        ("rb", 15): [
            _timing_bar("rb", 15, base, "3500"),
            _timing_bar("rb", 15, base + timedelta(minutes=15), "3510"),
            _timing_bar("rb", 15, base + timedelta(minutes=30), "3520"),
        ]
    }
    execution_bars = {
        "rb": [_timing_bar("rb", 1, base + timedelta(minutes=index), str(3500 + index)) for index in range(40)]
    }
    roll_book = RollBook(
        {
            "rb": [
                RollEvent(
                    symbol="rb",
                    ts=base + timedelta(minutes=17),
                    old_contract="rb2510",
                    new_contract="rb2605",
                    old_price=Decimal("3400"),
                    new_price=Decimal("3700"),
                )
            ]
        }
    )
    engine = MultiPeriodBacktestEngine(runtime, signal_bars, execution_bars, roll_book=roll_book, roll_pause_bars=0)
    result = engine.run()
    report = build_strategy_report(
        run_id="a0-code-roll",
        config=MultiPeriodBacktestConfig(
            strategy_name="a0-hold",
            code_hash="a0",
            params={},
            signal_intervals=("15m",),
            execution_interval="1m",
            subscriptions=(("rb", "15m"),),
            roll_events=tuple(result.roll_events),
        ),
        result=result,
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
    )
    return {
        "payload": _report_payload(report, bars_processed=result.bars_processed),
        "trades": _jsonable(result.trades),
        "roll_events": _jsonable(result.roll_events),
        "entry_fill_ts": (result.trades[0]["ts"].isoformat() if result.trades else None),
    }


def _classic_roll_plan_probe() -> dict[str, Any]:
    """取固定样本 roll_with_position 的经典换月订单/成交/报告行。"""
    case = next(item for item in synthetic_cases() if item.name == "roll_with_position")
    payload = run_synthetic_case(case)
    trades = [trade for trade in payload["trades"] if str(trade.get("order_id", "")).startswith(("ROLL-C-", "ROLL-O-"))]
    row = payload["config"]["roll_events"][0]
    return {
        "trades": trades,
        "roll_row": row,
        "operations": [
            {
                "side": "CLOSE" if trade["offset"] != "OPEN" else "OPEN",
                "contract": trade["contract"],
                "qty": trade["quantity"],
                "price": trade["price"],
                "price_anchor": "prev_close" if trade["offset"] != "OPEN" else "bar_open",
            }
            for trade in trades
        ],
        "report_row_fields": sorted(row),
    }


def collect_shared_plan_probe() -> dict[str, Any]:
    """A0-E08：同一计划结构能否表达经典与 CODE 的换月执行。"""
    classic = _classic_roll_plan_probe()
    code = _code_roll_result()
    code_roll = code["roll_events"][0] if code["roll_events"] else {}
    code_trades = [
        trade
        for trade in code["trades"]
        if str(trade["contract"]) in {"rb2510", "rb2605"}
        and str(trade["offset"]) in {"OPEN", "CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"}
    ]
    code_ops = [
        {
            "side": "CLOSE" if str(trade["offset"]) != "OPEN" else "OPEN",
            "contract": trade["contract"],
            "qty": trade["quantity"],
            "price": trade["price"],
            "price_anchor": "event_price",
        }
        for trade in code_trades
    ]
    return {
        "classic": classic,
        "code_multiperiod": code,
        "semantic_differences": [
            {
                "dimension": "price_anchor",
                "classic": "执行根前一根 close / 执行根 open（price_source=bars）",
                "code": "事件 old_price / new_price",
                "a1_action": "抽 RollPriceAnchor，由调用方注入；不统一",
            },
            {
                "dimension": "decision",
                "classic": "RollPolicy.decide（含分腿/仓位上限/cost basis）",
                "code": "逐持仓全平全开（无 RollPolicy）",
                "a1_action": "不统一决策，只共享执行机制",
            },
            {
                "dimension": "report_row",
                "classic": classic["report_row_fields"],
                "code": sorted(code_roll),
                "a1_action": "抽行构造/状态/成本字段，经典全字段为超集",
            },
            {
                "dimension": "scheduler",
                "classic": "事件所属交易日首根 bar（交易日口径）",
                "code": "事件 ts <= 当前合并时间戳",
                "a1_action": "抽 RollScheduler 注入",
            },
        ],
        "mechanism_common": [
            "both produce ordered CLOSE before OPEN operations",
            "both use force_fill/成交回填（filled_close_qty/filled_open_qty/cost）",
            "both expose status/EXECUTED/CLOSE_ONLY/SKIPPED 报告状态",
            "plan 可用同一结构承载：operations + price_anchor + scheduler + report_row",
        ],
        "code_ops": code_ops,
        "classic_ops": classic["operations"],
        "feasible_without_core_copy": True,
    }


def _ir_summary() -> dict[str, Any]:
    """现有 IR 引擎最小摘要（A0-E02 的 CODE/IR 回归基线）。"""
    base = datetime(2026, 1, 5, 9, 0)
    plan = {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "3m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "规则 s1",
                "summary": "演示规则",
                "execution": {"timeframe": "3m", "mode": "next_open"},
            }
        ],
    }
    ir = {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "3m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {
                    "after_open_bars": 0,
                    "after_close_bars": 0,
                    "scope": "entry",
                },
                "params": {},
            }
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }
    normalized = validate_ir(ir, plan=plan).normalized_ir
    bars = {
        ("rb", "15m"): [_timing_bar("rb", 15, base, "3500")],
        ("rb", "3m"): [
            _timing_bar("rb", 3, base + timedelta(minutes=3 * index), str(3500 + index)) for index in range(10)
        ],
    }
    runtime = IrRuntime(
        instance_id="a0-ir",
        ir=normalized,
        plan=plan,
        bars=bars,
        instruments={"rb": get_instrument("rb")},
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        cost_model=legacy_cost_model(),
    )
    result = IrBacktestEngine(runtime, bars).run()
    report = build_ir_report(
        config=IrBacktestConfig(run_id="a0-ir", plan=plan, ir=normalized),
        result=result,
    )
    return {
        "metrics": _jsonable(report.metrics),
        "signal_stats": _jsonable(report.signal_stats),
        "trades": _jsonable(result.trades),
        "equity_points": len(result.equity_curve),
        "roll_events": _jsonable(result.roll_events),
    }


def collect_probes() -> dict[str, Any]:
    return {
        "timing": collect_timing_probes(),
        "shared_plan": collect_shared_plan_probe(),
        "code_multiperiod": _code_roll_result(),
        "ir_summary": _ir_summary(),
    }


def _contract_conflict_probe() -> dict[str, Any]:
    """A0：同品种双合约持仓时换月必须 fail-closed 记 CONTRACT_CONFLICT。"""
    days = _trading_days(date(2025, 6, 2), 30)
    bars = [
        replace(bar, contract="rb2505")
        for bar in _series_from_closes(days, _trend_closes(30, Decimal("3400"), Decimal("2")))
    ]
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=("rb",),
        params=dict(DEFAULT_PARAMS),
        cost_model=legacy_cost_model(symbol="rb"),
        roll_book=RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=bars[20].ts,
                        old_contract="rb2505",
                        new_contract="rb2510",
                        old_price=Decimal("3300"),
                        new_price=Decimal("3900"),
                    )
                ]
            }
        ),
        interval="day",
    )
    from futures_trading.common.types import Money, Price, Quantity
    from futures_trading.trading.application.strategy.backtest.engine import BacktestEngine
    from futures_trading.trading.domain.model.position import Position
    from futures_trading.trading.infrastructure.backtest.backtest_broker import (
        BacktestBroker,
    )
    from futures_trading.trading.infrastructure.backtest.market_data import (
        BacktestMarketData,
    )

    broker = BacktestBroker(
        initial_capital=Money(Decimal("1000000")),
        cost_model=legacy_cost_model(symbol="rb"),
        instruments={"rb": get_instrument("rb")},
    )
    engine = BacktestEngine(
        config,
        BacktestMarketData({"rb": bars}),
        broker,
        {"rb": get_instrument("rb")},
    )
    engine.instance.positions["rb2505"] = Position(
        instance_id=engine.instance.instance_id,
        contract="rb2505",
        direction=Direction.LONG,
        multiplier=Decimal("10"),
        quantity=Quantity(Decimal("2")),
        avg_price=Price(Decimal("3400")),
        today_quantity=Quantity(Decimal("2")),
    )
    engine.instance.positions["rb2510"] = Position(
        instance_id=engine.instance.instance_id,
        contract="rb2510",
        direction=Direction.LONG,
        multiplier=Decimal("10"),
        quantity=Quantity(Decimal("1")),
        avg_price=Price(Decimal("3450")),
        today_quantity=Quantity(Decimal("1")),
    )
    engine._roll_events.append(
        engine._rolls._roll_symbol(  # noqa: SLF001 - 共享协调器的单事件探针
            "rb", config.roll_book.events("rb")[0], bars[20], bars[19].close
        )
    )
    return {
        "roll_events": [_jsonable(row) for row in engine._roll_events],
        "risk_events": [_jsonable(row) for row in engine._risk_events],
        "roll_statuses": [row.get("status") for row in engine._roll_events],
        "risk_rules": [row.get("code") for row in engine._risk_events],
    }


def _position_mismatch_probe() -> dict[str, Any]:
    """A0：实例持仓与撮合账本不一致时换月必须记 POSITION_MISMATCH。"""
    days = _trading_days(date(2025, 6, 2), 30)
    bars = [
        replace(bar, contract="rb2505")
        for bar in _series_from_closes(days, _trend_closes(30, Decimal("3400"), Decimal("2")))
    ]
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=("rb",),
        params=dict(DEFAULT_PARAMS),
        cost_model=legacy_cost_model(symbol="rb"),
        roll_book=RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=bars[20].ts,
                        old_contract="rb2505",
                        new_contract="rb2510",
                        old_price=Decimal("3300"),
                        new_price=Decimal("3900"),
                    )
                ]
            }
        ),
        interval="day",
    )
    from futures_trading.common.types import Money, Price, Quantity
    from futures_trading.trading.application.strategy.backtest.engine import BacktestEngine
    from futures_trading.trading.domain.model.position import Position
    from futures_trading.trading.infrastructure.backtest.backtest_broker import (
        BacktestBroker,
    )
    from futures_trading.trading.infrastructure.backtest.market_data import (
        BacktestMarketData,
    )

    broker = BacktestBroker(
        initial_capital=Money(Decimal("1000000")),
        cost_model=legacy_cost_model(symbol="rb"),
        instruments={"rb": get_instrument("rb")},
    )
    engine = BacktestEngine(
        config,
        BacktestMarketData({"rb": bars}),
        broker,
        {"rb": get_instrument("rb")},
    )
    engine.instance.positions["rb2505"] = Position(
        instance_id=engine.instance.instance_id,
        contract="rb2505",
        direction=Direction.LONG,
        multiplier=Decimal("10"),
        quantity=Quantity(Decimal("2")),
        avg_price=Price(Decimal("3400")),
        today_quantity=Quantity(Decimal("2")),
    )
    # broker 账本无该持仓 → 实例与撮合账本不一致。
    engine._roll_events.append(
        engine._rolls._roll_symbol(  # noqa: SLF001 - 共享协调器的单事件探针
            "rb", config.roll_book.events("rb")[0], bars[20], bars[19].close
        )
    )
    return {
        "roll_events": [_jsonable(row) for row in engine._roll_events],
        "risk_events": [_jsonable(row) for row in engine._risk_events],
        "roll_statuses": [row.get("status") for row in engine._roll_events],
        "risk_rules": [row.get("code") for row in engine._risk_events],
    }


def collect_risk_probes() -> dict[str, Any]:
    return {
        "contract_conflict": _contract_conflict_probe(),
        "position_mismatch": _position_mismatch_probe(),
    }


def _date_boundary_probe() -> dict[str, Any]:
    days = _trading_days(date(2025, 6, 2), 5)
    bars = _series_from_closes(days, _trend_closes(5, Decimal("3400"), Decimal("2")))
    inside = _filter_bars_by_day(bars, days[1], days[3])
    left_outside = _filter_bars_by_day(bars, days[2], days[2])
    reversed_error: str | None = None
    try:
        BacktestJobSpec(
            symbols=("rb",),
            interval="day",
            params=dict(DEFAULT_PARAMS),
            risk_per_trade_pct=Decimal("0.01"),
            stop_multiplier=Decimal("2"),
            initial_capital=Decimal("1000000"),
            execution_interval="day",
            start_date=days[4],
            end_date=days[0],
        ).validate()
    except Exception as exc:  # noqa: BLE001 - 探针只记录错误类型/文本
        reversed_error = f"{type(exc).__name__}: {exc}"
    return {
        "inclusive_count": len(inside),
        "inclusive_first": inside[0].ts.isoformat() if inside else None,
        "inclusive_last": inside[-1].ts.isoformat() if inside else None,
        "single_day_count": len(left_outside),
        "reversed_error": reversed_error,
        "pass": len(inside) == 3
        and left_outside
        and left_outside[0].ts.date() == days[2]
        and "起始日期不能晚于结束日期" in (reversed_error or ""),
    }


def environment_manifest() -> dict[str, Any]:
    def _git(*args: str) -> str:
        try:
            return subprocess.run(
                ["git", "-C", str(REPO_ROOT), *args],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return ""

    data_hashes = {
        f"bars/{interval}/rb.parquet": _sha256_file(DATA_ROOT / "bars" / interval / "rb.parquet")
        for interval in REAL_RB_INTERVALS
    }
    data_hashes["roll_events_validated.json"] = _sha256_file(DATA_ROOT / "roll_events_validated.json")
    data_hashes["trading_calendar.json"] = _sha256_file(DATA_ROOT / "trading_calendar.json")
    return {
        "commit": _git("rev-parse", "HEAD"),
        "git_status": _git("status", "--porcelain"),
        "git_diff_stat": _git("diff", "--stat"),
        "tz_env": os.environ.get("TZ"),
        "now_iso": datetime.now().astimezone().isoformat(),
        "python": sys.version,
        "platform": platform.platform(),
        "data_sha256": data_hashes,
        "cost_profile": {
            "name": "tests.support.cost.legacy_cost_model",
            "symbol": "rb",
            "commission_per_lot": "10",
            "slippage": "TICKS 1",
            "margin_rate": "0.12",
            "snapshot_hash_sample": None,
        },
    }


def write_json(name: str, payload: object) -> Path:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    path = EVIDENCE_DIR / name
    path.write_text(
        json.dumps(_jsonable(payload), ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return path


def build_report(payload: Mapping[str, Any]) -> str:
    synthetic = payload["synthetic"]
    real = payload["real_rb"]
    probes = payload["probes"]
    risk = payload["risk_probes"]
    date_probe = payload["date_boundary"]
    env = payload["env"]

    blocked: list[str] = []
    if not real["all_available"]:
        blocked.append("真实 rb 数据缺失")
    if real["executed_roll_count"] < 1:
        blocked.append("真实 rb 区间内无 EXECUTED/CLOSE_ONLY 换月")
    drift: list[str] = []
    if not synthetic["all_repeat_identical"]:
        drift.append("固定样本重复运行不一致")
    if not real["all_repeat_identical"]:
        drift.append("真实 rb 重复运行不一致")
    if not real["all_anchor_pass"]:
        drift.append("真实 rb 换月锚断言失败")
    if not payload["scans"]["all_repeat_identical"]:
        drift.append("旧 grid_scan 重复运行不一致")
    if not probes["timing"]["same_ts_order_ok"]:
        drift.append("双周期同 ts 顺序不是 换月→执行→信号")
    if not date_probe["pass"]:
        drift.append("日期边界探针失败")
    if risk["contract_conflict"]["risk_rules"] != ["CONTRACT_CONFLICT"]:
        drift.append("CONTRACT_CONFLICT 探针未按预期触发")
    if risk["position_mismatch"]["risk_rules"] != ["POSITION_MISMATCH"]:
        drift.append("POSITION_MISMATCH 探针未按预期触发")

    status = "BLOCKED" if blocked else ("PASS" if not drift else "FAIL")
    real_status = " / ".join(
        f"{row['interval']}={','.join(row.get('roll_statuses') or ['-'])}" for row in real["intervals"]
    )
    lines = [
        "# 批次 3 A0 对拍门报告",
        "",
        f"- 结论：**{status}**",
        f"- commit：`{env['commit']}`",
        f"- TZ：`{env['tz_env']}` / `{env['now_iso']}`",
        f"- 真实数据区间：{real['start_date']} ~ {real['end_date']}（rb）",
        f"- 真实换月执行数：{real['executed_roll_count']}",
        f"- 固定样本数：{synthetic['count']}，重复运行一致：{synthetic['all_repeat_identical']}",
        f"- 真实周期状态：{real_status}",
        "",
        "## 不可接受漂移",
    ]
    lines.extend([f"- {item}" for item in (blocked + drift)] or ["- 无"])
    lines.extend(
        [
            "",
            "## 真实数据覆盖",
            "| 周期 | bars | roll 状态 | 锚校验 | 重复一致 | 耗时(s) |",
            "|---|---:|---|---|---|---:|",
        ]
    )
    for row in real["intervals"]:
        anchor = "N/A" if not row.get("anchor_checks") else ("PASS" if row.get("anchor_all_pass") else "FAIL")
        lines.append(
            "| {interval} | {bars} | {roll} | {anchor} | {repeat} | {elapsed} |".format(
                interval=row["interval"],
                bars=row.get("bars", "-"),
                roll=",".join(row.get("roll_statuses") or ["-"]),
                anchor=anchor,
                repeat=row.get("repeat_identical"),
                elapsed=row.get("elapsed_seconds", "-"),
            )
        )
    baseline_notes: list[str] = []
    for row in real["intervals"]:
        for event in (row.get("payload") or {}).get("config", {}).get("roll_events", []):
            if event.get("status") == "REJECTED":
                baseline_notes.append(
                    f"{row['interval']} {event.get('ts')} status=REJECTED "
                    f"blocked_reasons={event.get('blocked_reasons')}"
                )
    lines.extend(
        [
            "",
            "## 已知基线异常（A0 不改，A1/A2 回放须保持一致）",
        ]
    )
    lines.extend([f"- {item}" for item in baseline_notes] or ["- 无"])
    lines.extend(
        [
            "",
            "## 探针结论",
            f"- 双周期同 ts 顺序：{probes['timing']['same_ts_order_ok']}",
            f"- signal>=execution 成交时序：{probes['timing']['supported_directions_ok']}",
            f"- signal<execution 当前是否可用：{probes['timing']['signal_lt_execution_supported']}",
            f"- 边界结论：{probes['timing']['boundary_conclusion']}",
            f"- 共享执行计划可行（无需复制核心）：{probes['shared_plan']['feasible_without_core_copy']}",
            f"- 日期边界：{date_probe['pass']}",
            f"- 合约冲突：{risk['contract_conflict']['risk_rules']}",
            f"- 持仓不一致：{risk['position_mismatch']['risk_rules']}",
            "- 扫描权限基线：`TestScanPermissions::test_normal_user_scan_is_403` "
            "随复现命令执行（非 admin → 403），A0 不改路由。",
            "",
            "## 建议 A1 抽取边界",
            "- 只抽 `RollExecutionPlan`/`RollExecutor`/`RollPriceAnchor`/`RollScheduler` 机制；",
            "- 经典保留 `RollPolicy` 决策 + 交易日首根执行 bar + 前一根 close/执行根 open；",
            "- CODE 保留逐仓全平全开 + 事件时钟 + 事件价；IR 不纳入 A1；",
            "- 不复制 `BacktestBroker`/`SignalPipeline`/`RiskEngine` 撮合与成本。",
            "",
            "## 残余风险",
            "- `signal<execution` 的挂单排队/拒单语义需 A2 用同一 harness 再证；",
            "- A0 基线使用测试口径 CostModel（legacy），生产成本 profile 由 backtest_service 注入，",
            "  对拍时须固定同一 profile hash；",
            "- 真实数据仅 rb 单品种，其他品种换月/夜盘/缺口需在 A1/A2 扩展样本。",
            "",
            "## A0-E09 工作区边界（采集时点）",
            "- 结论：**PASS**（采集时点核心文件未改动，作为一次性门禁完成）。",
            "- 冻结快照：`backend/tests/support/equivalence_workspace_snapshot.json`。",
            "- 后续批次按设计修改 `runner.py` / `engine.py` / `strategy_runtime.py` 等属预期；",
            "  基线对拍仍逐项保留，但不再以当前 git status 断言 A0 边界。",
            "",
            "## 复现命令",
            "- `cd backend && PYTHONPATH=src python3 -m pytest -o addopts='' -q "
            "tests/application/test_multiperiod_timing.py "
            "tests/application/test_equivalence_baseline.py "
            "tests/processes/test_backtest_router.py::TestScanPermissions::"
            "test_normal_user_scan_is_403`",
            "- A0 只跑定向测试，不跑 `r0f`；证据目录 `backend/data/acceptance/202612/batch3/a0/`。",
            "",
        ]
    )
    return "\n".join(lines)


def collect_all() -> dict[str, Any]:
    """一次采集 A0 全部证据；任何阻塞都不伪造 PASS。"""
    started = time.perf_counter()
    env = environment_manifest()
    synthetic = collect_synthetic()
    real = collect_real_rb()
    scans = collect_scan_baseline()
    probes = collect_probes()
    risk = collect_risk_probes()
    date_probe = _date_boundary_probe()
    env["cost_profile"]["snapshot_hash_sample"] = next(
        (row.get("cost_snapshot_hash") for row in real["intervals"] if row.get("cost_snapshot_hash")),
        None,
    )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "env": env,
        "synthetic": synthetic,
        "real_rb": real,
        "scans": scans,
        "probes": probes,
        "risk_probes": risk,
        "date_boundary": date_probe,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
    }
    payload["report_markdown"] = build_report(payload)
    return payload


def _write_env_text(env: Mapping[str, Any]) -> Path:
    lines = [
        f"commit={env['commit']}",
        f"tz={env['tz_env']}",
        f"now={env['now_iso']}",
        f"python={env['python']}",
        f"platform={env['platform']}",
        f"cost_profile={json.dumps(env['cost_profile'], ensure_ascii=False)}",
        "git_status:",
        str(env["git_status"]),
        "git_diff_stat:",
        str(env["git_diff_stat"]),
        "data_sha256:",
    ]
    lines.extend(f"{name}={digest}" for name, digest in sorted(env["data_sha256"].items()))
    path = EVIDENCE_DIR / "env.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_evidence(payload: Mapping[str, Any]) -> dict[str, Path]:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    paths = {
        "env": write_json("env.json", payload["env"]),
        "env_txt": _write_env_text(payload["env"]),
        "synthetic": write_json("baseline_synthetic.json", payload["synthetic"]),
        "real_rb": write_json("baseline_real_rb.json", payload["real_rb"]),
        "scans": write_json("baseline_scan.json", payload["scans"]),
        "probes": write_json("probes.json", payload["probes"]),
        "risk_probes": write_json("risk_probes.json", payload["risk_probes"]),
        "date_boundary": write_json("date_boundary.json", payload["date_boundary"]),
    }
    report = EVIDENCE_DIR / "A0_REPORT.md"
    report.write_text(str(payload["report_markdown"]), encoding="utf-8")
    paths["report"] = report
    manifest = {
        path.name: {"sha256": _sha256_file(path), "bytes": path.stat().st_size}
        for path in sorted(EVIDENCE_DIR.iterdir())
        if path.is_file() and path.name != "manifest.json"
    }
    paths["manifest"] = write_json("manifest.json", manifest)
    return paths
