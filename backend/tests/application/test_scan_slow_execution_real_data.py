"""A2c-E10：真实离线数据慢执行扫描（backend/data/bars，无需 CTP）。

至少 3 个品种（rb + TA/MA）× 3 个慢执行组合（1m→15m、5m→30m、15m→60m）；
数据缺失/区间不足记 BLOCKED，不判代码失败。证据写
``backend/data/acceptance/202612/batch3/a2c/``（gitignored）。
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.trading.application.roll import RollBook, normalize_contracts
from futures_trading.trading.application.strategy.backtest import scan as scan_service
from futures_trading.trading.application.strategy.backtest.backtest_service import _filter_bars_by_day
from futures_trading.trading.application.strategy.backtest.builtin_signal_runtime import (
    BuiltinSignalRuntime,
)
from futures_trading.trading.application.strategy.backtest.engine import BacktestConfig
from futures_trading.trading.application.strategy.backtest.scan import (
    ScanData,
    execute_scan,
    normalize_scan,
)
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestEngine,
)
from futures_trading.trading.application.strategy.pending_execution import empty_pending_stats
from futures_trading.trading.domain.model.strategy import StrategyType
from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT, load_bars
from tests.support.cost import default_cost_model

EVIDENCE_DIR = DATA_ROOT / "acceptance" / "202612" / "batch3" / "a2c"
SYMBOLS = ("rb", "TA", "MA")
COMBOS = (("1m", "15m"), ("5m", "30m"), ("15m", "60m"))
START = date(2025, 9, 1)
END = date(2025, 9, 30)
PARAMS = {"fast_window": 10, "slow_window": 30, "atr_window": 20}


def _load(symbol: str, interval: str):
    bars = load_bars(symbol, interval)
    if not bars:
        return None
    chosen = _filter_bars_by_day(bars, START, END)
    if len(chosen) < 2:
        return None
    return normalize_contracts({symbol: chosen})[symbol]


def _run_pending_audit(
    symbol: str,
    signal_interval: str,
    execution_interval: str,
    signal_bars,
    execution_bars,
) -> list[dict[str, object]]:
    """独立 run 采集真实数据的 pending 审计（扫描响应本身不暴露逐笔审计）。"""
    del execution_interval
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=(symbol,),
        params=dict(PARAMS),
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        cost_model=default_cost_model(symbol=symbol),
        roll_book=RollBook({}),
        interval=signal_interval,
    )
    runtime = BuiltinSignalRuntime(config, {symbol: get_instrument(symbol)})
    engine = MultiPeriodBacktestEngine(
        runtime,
        {(symbol, scan_service._interval_minutes(signal_interval)): signal_bars},
        {symbol: execution_bars},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
    )
    result = engine.run()
    return [dict(row) for row in result.pending_audit]


def _write_json(name: str, payload: object) -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / name).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def test_scan_slow_execution_real_offline_data() -> None:
    summary: list[dict[str, object]] = []
    audit_sample: list[dict[str, object]] = []
    blocked: list[dict[str, object]] = []
    created_total = 0

    for symbol in SYMBOLS:
        try:
            get_instrument(symbol)
        except KeyError:
            blocked.append({"symbol": symbol, "reason": "instrument_missing"})
            continue
        for signal_interval, execution_interval in COMBOS:
            signal_bars = _load(symbol, signal_interval)
            execution_bars = _load(symbol, execution_interval)
            if signal_bars is None or execution_bars is None:
                blocked.append(
                    {
                        "symbol": symbol,
                        "signal_interval": signal_interval,
                        "execution_interval": execution_interval,
                        "reason": "bars_missing_or_range_too_short",
                    }
                )
                continue
            raw = {
                "symbols": [symbol],
                "signal_intervals": [signal_interval],
                "execution_interval": execution_interval,
                "params": dict(PARAMS),
                "grid": {"fast_window": [PARAMS["fast_window"]]},
                "initial_capital": "1000000",
                "risk_per_trade_pct": "0.01",
                "stop_multiplier": "2",
                "start_date": START.isoformat(),
                "end_date": END.isoformat(),
            }
            plan = normalize_scan(raw)
            data = ScanData(
                signal_bars={
                    (symbol, scan_service._interval_minutes(signal_interval)): signal_bars
                },
                execution_bars={symbol: execution_bars},
                instruments={symbol: get_instrument(symbol)},
                roll_book=RollBook({}),
            )
            response = execute_scan(plan, data, default_cost_model(symbol=symbol))
            row = response["results"][0]
            stats = row["pending_stats"]
            created_total += int(stats["created"])
            summary.append(
                {
                    "symbol": symbol,
                    "signal_interval": signal_interval,
                    "execution_interval": execution_interval,
                    "signal_bars": len(signal_bars),
                    "execution_bars": len(execution_bars),
                    "signal_first_ts": signal_bars[0].ts.isoformat(),
                    "signal_last_ts": signal_bars[-1].ts.isoformat(),
                    "execution_first_ts": execution_bars[0].ts.isoformat(),
                    "execution_last_ts": execution_bars[-1].ts.isoformat(),
                    "pending_stats": stats,
                    "round_trips": row["round_trips"],
                    "sharpe": row["sharpe"],
                }
            )
            # 真实数据逐笔审计：选中小样本组合，另一路 run 采集（扫描响应不暴露）。
            if (symbol, signal_interval, execution_interval) in {
                ("rb", "15m", "60m"),
                ("rb", "5m", "30m"),
                ("MA", "15m", "60m"),
                ("TA", "5m", "30m"),
            }:
                audit_sample.extend(
                    _run_pending_audit(
                        symbol,
                        signal_interval,
                        execution_interval,
                        signal_bars,
                        execution_bars,
                    )
                )

    payload = {
        "start_date": START.isoformat(),
        "end_date": END.isoformat(),
        "params": dict(PARAMS),
        "symbols": list(SYMBOLS),
        "combos": [list(combo) for combo in COMBOS],
        "summary": summary,
        "audit_sample": audit_sample,
        "blocked": blocked,
        "created_total": created_total,
        "pending_stat_keys": list(empty_pending_stats()),
    }
    # 每个状态保留最多 10 条真实审计行，避免证据文件过大。
    by_status: dict[str, list[dict[str, object]]] = {}
    for row in audit_sample:
        by_status.setdefault(str(row["status"]), []).append(row)
    audit_sample = [
        row for rows in by_status.values() for row in rows[:10]
    ]
    payload["audit_status_counts"] = {
        status: len(rows) for status, rows in sorted(by_status.items())
    }
    _write_json("summary.json", payload)
    (EVIDENCE_DIR / "pending_audit.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in audit_sample) + "\n",
        encoding="utf-8",
    )
    # §17.9 无未来函数硬断言：逐笔确认输入不得晚于决策 bar open。
    for row in audit_sample:
        input_ts = row.get("confirmation_input_ts")
        decision_ts = row.get("decision_bar_ts")
        if input_ts is not None and decision_ts is not None:
            assert str(input_ts) <= str(decision_ts), row
        if row.get("fill_ts") is not None:
            assert str(row["fill_ts"]) >= str(decision_ts), row

    if len(summary) < 3:
        pytest.skip(
            "真实离线数据不足 3 个成功慢执行组合（BLOCKED）："
            + json.dumps(blocked, ensure_ascii=False)
        )
    assert len(summary) == len(SYMBOLS) * len(COMBOS)
    assert created_total > 0
    # 同一请求重复执行：结果与 pending 统计逐字符串一致（INV-B3-28）。
    symbol, signal_interval, execution_interval = "rb", "5m", "30m"
    signal_bars = _load(symbol, signal_interval)
    execution_bars = _load(symbol, execution_interval)
    if signal_bars is not None and execution_bars is not None:
        raw = {
            "symbols": [symbol],
            "signal_intervals": [signal_interval],
            "execution_interval": execution_interval,
            "params": dict(PARAMS),
            "grid": {"fast_window": [PARAMS["fast_window"]]},
            "initial_capital": "1000000",
            "risk_per_trade_pct": "0.01",
            "stop_multiplier": "2",
        }
        plan = normalize_scan(raw)
        data = ScanData(
            signal_bars={
                (symbol, scan_service._interval_minutes(signal_interval)): signal_bars
            },
            execution_bars={symbol: execution_bars},
            instruments={symbol: get_instrument(symbol)},
            roll_book=RollBook({}),
        )
        first = execute_scan(plan, data, default_cost_model(symbol=symbol))
        second = execute_scan(plan, data, default_cost_model(symbol=symbol))
        assert first == second
