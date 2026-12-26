"""滚动回测边界、IR 重入预热、缺失元数据候选的回归测试。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from futures_trading.common import instrument_registry
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.trading_calendar import trading_day_of
from futures_trading.common.types import Price
from futures_trading.trading.application.strategy.backtest.rolling_replay import range_end_exclusive
from tests.application.test_rolling_backtest import _as_dt, _make_bar, _run_case
from tests.support.rolling import (
    CODE_MEMBERSHIP,
    END,
    POLICY,
    MinuteFeeder,
    make_code_spec,
    make_ir_spec,
    synthetic_15m_bars,
    synthetic_timeline,
)

CODE_RANGE_END = '''
from datetime import datetime
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class RangeEndLateCode(Strategy):
    """仅在 end_date 之后下一交易日 21:00 夜盘才开仓：用于验证越界 bar 不进入回测。"""
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        if bar.ts >= datetime(2025, 12, 19, 21, 0) and ctx.position(bar.symbol) is None:
            ctx.open(bar.symbol, "LONG", lots=1, reason="after-range")
'''


class TestRollingReviewFixes:
    def test_range_end_excludes_next_trading_day_night_bars(self, tmp_path: Path) -> None:
        """末日边界：end_date=周五时，周五 21:00 起归属下一交易日的夜盘不得进入数据/事件/成交/权益。"""
        boundary = datetime(2025, 12, 19, 21, 0)  # 周五 21:00 = 下周一（Dec22）首段起点
        assert range_end_exclusive(END) == boundary
        assert range_end_exclusive(date(2025, 12, 22)) == datetime(2025, 12, 22, 21, 0)
        # 非交易日 end_date（周六/周日）右端点仍为上一交易日 21:00（不含周末，也不含周五夜盘）
        assert range_end_exclusive(date(2025, 12, 20)) == boundary
        assert range_end_exclusive(date(2025, 12, 21)) == boundary
        # 在正常合成 bars 之外追加周五 21:00..22:00 的下一交易日（周一）15m 夜盘 bar；
        # 旧实现右端为 Sat 00:00，会把这些 bar 读入并在午夜截断后执行。
        bars = synthetic_15m_bars()
        late = [
            _make_bar("rb", datetime(2025, 12, 19, hour, minute), minutes=15)
            for hour, minute in ((21, 0), (21, 15), (21, 30), (21, 45), (22, 0))
        ]
        bars["rb"] = sorted([*bars["rb"], *late], key=lambda item: item.ts)
        feeder = MinuteFeeder(bars)
        report, artifact, fed = _run_case(
            tmp_path, make_code_spec(CODE_RANGE_END), feeder=feeder, run_id="bt-range-end"
        )

        def _equity_ts(point: Any) -> datetime:
            value = point["ts"] if isinstance(point, dict) else point[0]
            return _as_dt(value)

        # 策略只会在越界夜盘开仓：修复后不触发、无成交、权益点全部早于边界。
        assert report.trades == []
        assert report.equity_curve
        assert all(_equity_ts(point) < boundary for point in report.equity_curve)
        # loader 请求区间也从不超过边界（[start,end) 的 end <= boundary）。
        assert fed.calls and all(call[2] < boundary and call[3] <= boundary for call in fed.calls)
        # 时间轴末日仍为 Dec19，未产生 Dec22 的事件/交易日。
        assert artifact["days"][-1]["effective_trading_day"] == "2025-12-19"
        assert artifact["summary"]["end_date"] == "2025-12-19"

    def test_ir_reentry_resets_indicators_and_preloads_warmup(self, tmp_path: Path) -> None:
        """IR 重入：exit-only 释放后重回 active 时重置 closed/series 并实际 preload warmup。"""
        bars_by_symbol = synthetic_15m_bars()
        rb_bars: list[Bar] = []
        for bar in bars_by_symbol["rb"]:
            day = trading_day_of(bar.ts)
            close = Decimal("1000")
            if day == date(2025, 12, 18):
                # Dec18 零成员日 rb 为 exit-only：早盘 close=300 触发平多并释放流；
                # 之后（未被读取的）日盘 bar close=1000 将作为 Dec19 重入的 warmup。
                close = Decimal("300") if bar.ts < datetime(2025, 12, 18, 9, 15) else Decimal("1000")
            elif day >= date(2025, 12, 19):
                close = Decimal("650")  # 重入后的新价：只有 warmup 后的 SMA(3) 使 650<SMA 成立
            elif day == date(2025, 12, 5) and bar.ts >= datetime(2025, 12, 5, 14, 30):
                close = Decimal("1200")  # 首次激活 warmup：SMA(3) 高位使首根 close=1000<SMA 开仓
            rb_bars.append(
                replace(
                    bar,
                    open=Price(close),
                    high=Price(close + Decimal("5")),
                    low=Price(close - Decimal("5")),
                    close=Price(close),
                )
            )
        bars_by_symbol["rb"] = sorted(rb_bars, key=lambda item: item.ts)
        feeder = MinuteFeeder(bars_by_symbol)

        def _cmp_op(op: str, right: dict[str, Any]) -> dict[str, Any]:
            return {
                "op": "CMP",
                "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                "cmp": op,
                "right": right,
            }

        sma3 = {"kind": "INDICATOR", "name": "sma", "params": {"period": 3}, "tf": "15m"}
        buy = _cmp_op("LT", sma3)
        sell = _cmp_op("LT", {"kind": "CONST", "value": "400"})
        plan = {
            "schema_version": 1,
            "source": "form_generated",
            "universe": dict(POLICY),
            "timeframes": {"execution": "15m", "evaluation": ["15m"]},
            "rules": [
                {
                    "id": "reentry",
                    "name": "重入预热",
                    "summary": "close<SMA(3) 开多；exit-only close<400 平仓",
                    "execution": {"timeframe": "15m", "mode": "next_open"},
                }
            ],
        }
        ir = {
            "schema_version": 1,
            "universe": dict(POLICY),
            "timeframes": {"execution": "15m", "evaluation": ["15m"]},
            "rules": [
                {
                    "id": "reentry",
                    "symbols": ["rb"],
                    "timeframes": ["15m"],
                    "evaluate_on": ["15m"],
                    "conditions": buy,
                    "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                    "execution": {"mode": "next_open"},
                    "state_machine": {
                        "initial": "FLAT",
                        "states": {
                            "FLAT": {
                                "on": [
                                    {
                                        "to": "LONG",
                                        "when": buy,
                                        "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                                    }
                                ]
                            },
                            "LONG": {
                                "on": [
                                    {
                                        "to": "FLAT",
                                        "when": sell,
                                        "actions": [{"type": "CLOSE", "scope": "rule"}],
                                    }
                                ]
                            },
                        },
                    },
                    "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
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
        spec = make_ir_spec(warmup_bars=2, plan=plan, ir=ir)
        report, artifact, _fed = _run_case(tmp_path, spec, feeder=feeder, run_id="bt-ir-reentry-warm")
        universe = report.config["universe"]

        # warmup 统计按实际 preload：rb 首次激活 Dec8 + 重入 Dec19 各 2 根；其余首次激活各 2 根。
        warmup = universe["warmup"]
        rb_entries = [row for row in warmup["entries"] if row["symbol"] == "rb"]
        assert [row["activation_day"] for row in rb_entries] == ["2025-12-08", "2025-12-19"]
        assert [row["actual"] for row in rb_entries] == [2, 2]
        assert warmup["expected_total"] == warmup["actual_total"] == 12
        assert warmup["insufficient"] is False

        # 重入前 Dec18 已平仓并释放；旧实现 stale _closed/_series 使 650 < SMA(3)≈416/650 不成立
        # → 永不重入开仓；修复后重置 + warmup（1000,1000）+ 当根 650 → SMA≈883>650 开仓。
        rb_trades = [trade for trade in report.trades if trade["symbol"] == "rb"]
        rb_opens = [trade for trade in rb_trades if trade["offset"] == "OPEN"]
        rb_closes = [trade for trade in rb_trades if trade["offset"] != "OPEN"]
        assert len(rb_opens) == 2
        assert [trading_day_of(_as_dt(trade["ts"])) for trade in rb_opens] == [
            date(2025, 12, 8),
            date(2025, 12, 19),
        ]
        assert len(rb_closes) == 1
        assert trading_day_of(_as_dt(rb_closes[0]["ts"])) == date(2025, 12, 18)
        # 重入信号来自 warmup 两根 1000 + 当根 650 → SMA=883.33>650 买入；成交落在 Dec19 生效日。
        assert _as_dt(rb_opens[1]["ts"]) >= datetime(2025, 12, 18, 21, 0)
        assert _as_dt(rb_opens[1]["ts"]) < datetime(2025, 12, 19, 15, 0)
        assert artifact["summary"]["warmup"]["actual_total"] == 12

    def test_metadata_missing_candidates_excluded_and_runtime_guarded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """缺失元数据：缺合约元数据的 EXCLUDED 候选不入 candidate_union，IR/CODE 不会因 KeyError 失败。"""
        original_spec_of = instrument_registry._spec_of

        def _missing_al(symbol: str) -> Any:
            return None if symbol == "al" else original_spec_of(symbol)

        monkeypatch.setattr(instrument_registry, "_spec_of", _missing_al)
        timeline, _catalog = synthetic_timeline(tmp_path)
        # 时间轴仍记录 al 的排除原因（可审计），但不作为可运行候选/成员。
        assert "al" not in timeline.candidate_union
        assert "al" not in timeline.member_union
        assert all("al" not in day.active for day in timeline.days)
        al_exclusions = [item for day in timeline.days for item in day.exclusions if item["symbol"] == "al"]
        assert al_exclusions and all(item["reason_code"] == "NO_INSTRUMENT_METADATA" for item in al_exclusions)
        # IR/CODE 用该时间轴构建：不会因 get_instrument('al') KeyError 整任务 FAILED。
        ir_report, ir_artifact, _feeder = _run_case(tmp_path, make_ir_spec(), feeder=None, run_id="bt-meta-missing-ir")
        assert "al" not in ir_report.config["universe"]["candidate_union"]
        assert "al" not in ir_artifact["summary"]["candidate_union"]
        assert all("al" not in day["active"] for day in ir_artifact["days"])
        code_report, _code_artifact, _feeder2 = _run_case(
            tmp_path,
            make_code_spec(CODE_MEMBERSHIP, warmup_bars=1),
            feeder=None,
            run_id="bt-meta-missing-code",
        )
        assert "al" not in code_report.config["universe"]["member_union"]
        assert {trade["symbol"] for trade in code_report.trades} <= {"rb", "hc", "zn", "cu"}
