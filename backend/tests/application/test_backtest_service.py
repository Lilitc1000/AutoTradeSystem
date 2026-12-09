"""回测任务服务：请求快照、权益文件、行情 NaN 归一化。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy.backtest import backtest_service as backtest_service
from futures_trading.trading.application.strategy.backtest.backtest_service import BacktestJobSpec
from futures_trading.trading.application.strategy.backtest.runner import BacktestReport
from futures_trading.trading.application.strategy.live.strategy_runtime import (
    RollPositionResult,
    StrategyRuntime,
)
from futures_trading.trading.infrastructure.backtest import backtest_store
from futures_trading.trading.infrastructure.market_data.parquet_store import df_to_bars
from tests.support.cost import legacy_cost_model

START = datetime(2026, 1, 5, tzinfo=UTC)


def _bar(ts: datetime) -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=1440,
        ts=ts,
        open=Price(Decimal("100")),
        high=Price(Decimal("101")),
        low=Price(Decimal("99")),
        close=Price(Decimal("100")),
        volume=Quantity(Decimal("10")),
        open_interest=Quantity(ZERO),
    )


class TestJobSpec:
    def test_symbols_dedup_and_decimals(self) -> None:
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb", "rb", "hc"],
                "interval": "15m",
                "params": {"fast_window": 5},
                "risk_per_trade_pct": "0.02",
                "stop_multiplier": "3",
                "initial_capital": "500000",
            }
        )
        assert spec.symbols == ("rb", "hc")
        assert spec.risk_per_trade_pct == Decimal("0.02")
        assert spec.stop_multiplier == Decimal("3")
        assert spec.interval_minutes() == 15
        assert spec.to_dict()["symbols"] == ["rb", "hc"]

    def test_interval_minutes(self) -> None:
        assert BacktestJobSpec.from_dict({"symbols": ["rb"], "interval": "day"}).interval_minutes() == 1440
        assert BacktestJobSpec.from_dict({"symbols": ["rb"], "interval": "4h"}).interval_minutes() == 240
        assert BacktestJobSpec.from_dict({"symbols": ["rb"], "interval": "1m"}).interval_minutes() == 1

    def test_nullable_strategy_fields_use_defaults(self) -> None:
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "interval": "day",
                "strategy_id": None,
                "strategy_version": None,
                "signal_intervals": None,
                "execution_interval": None,
            }
        )
        assert spec.strategy_id is None
        assert spec.strategy_version == 1
        assert spec.signal_intervals == ()
        assert spec.execution_interval == "1m"

    def test_empty_symbols_rejected(self) -> None:
        with pytest.raises(ValidationError, match="不能为空"):
            BacktestJobSpec.from_dict({"symbols": []})

    def test_missing_data_rejected(self) -> None:
        spec = BacktestJobSpec.from_dict({"symbols": ["NOT_A_SYMBOL"], "interval": "day"})
        with pytest.raises(ValidationError, match="无 day 历史数据"):
            spec.validate()

    def test_roll_adjust_defaults_to_ratio(self) -> None:
        # B-5：旧任务快照没有 roll_adjust 字段时仍按 ratio 运行。
        spec = BacktestJobSpec.from_dict({"symbols": ["rb"], "interval": "day"})
        assert spec.roll_adjust == "ratio"
        assert spec.to_dict()["roll_adjust"] == "ratio"

    @pytest.mark.parametrize("value", ["difference", "ratio", "none"])
    def test_roll_adjust_accepts_three_modes_and_roundtrips(self, value: str) -> None:
        spec = BacktestJobSpec.from_dict(
            {"symbols": ["rb"], "interval": "day", "roll_adjust": value}
        )
        assert spec.roll_adjust == value
        again = BacktestJobSpec.from_dict(spec.to_dict())
        assert again.roll_adjust == value

    def test_invalid_roll_adjust_rejected(self) -> None:
        with pytest.raises(ValidationError, match="roll_adjust"):
            BacktestJobSpec.from_dict(
                {"symbols": ["rb"], "interval": "day", "roll_adjust": "backward"}
            )

    def test_legacy_buy_sell_code_is_rejected_for_backtest(self) -> None:
        """CODE 回测与实盘共用 SDK v2；旧交易 API 直接拒绝，不做回退实现。"""
        legacy = (
            "from futures_trading.strategy_sdk import Strategy, Context, Bar\n"
            "class Demo(Strategy):\n"
            "    def on_bar(self, ctx: Context, bar: Bar) -> None:\n"
            "        ctx.buy('rb', reason='legacy')\n"
        )
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "strategy_code": legacy,
                "signal_intervals": ["15m"],
                "execution_interval": "1m",
            }
        )
        with pytest.raises(ValidationError, match="旧 SDK API"):
            spec.validate()


def _extend_calendar_to_2024(cache: Path) -> None:
    """conftest 测试日历默认只覆盖 2025-2027；load_inputs 会按区间裁剪真实
    换月事件（2024 起），区间用例需补 2024 覆盖（与全历史 1m 用例同口径）。"""
    from futures_trading.common import trading_calendar

    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["holidays"] = sorted(
        {*payload.get("holidays", []), "2024-01-01", "2024-05-01"}
        | {f"2024-02-{day:02d}" for day in range(12, 17)}
        | {f"2024-10-{day:02d}" for day in range(1, 8)}
    )
    cache.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    trading_calendar.reset_cache()


class TestDateRange:
    """R-11.3：可选起止日期（ISO date，自然日含边界）。"""

    def test_from_dict_parses_and_serializes_dates(self) -> None:
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "start_date": "2026-01-05",
                "end_date": "2026-01-10",
            }
        )
        assert spec.start_date == date(2026, 1, 5)
        assert spec.end_date == date(2026, 1, 10)
        payload = spec.to_dict()
        assert payload["start_date"] == "2026-01-05"
        assert payload["end_date"] == "2026-01-10"

    def test_invalid_date_format_rejected(self) -> None:
        with pytest.raises(ValidationError, match="start_date 日期格式非法"):
            BacktestJobSpec.from_dict({"symbols": ["rb"], "start_date": "2026-13-01"})

    def test_start_after_end_rejected(self) -> None:
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "start_date": "2026-01-10",
                "end_date": "2026-01-05",
            }
        )
        with pytest.raises(ValidationError, match="起始日期不能晚于结束日期"):
            spec.validate()

    def test_no_dates_keeps_all_bars(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bars = [_bar(START + timedelta(days=offset)) for offset in range(5)]
        monkeypatch.setattr(backtest_service, "load_bars", lambda *_: bars)
        spec = BacktestJobSpec.from_dict({"symbols": ["rb"]})
        _config, loaded, _instruments = backtest_service.load_inputs(spec)
        assert loaded["rb"] == bars

    def test_filter_includes_start_and_end_days(
        self, monkeypatch: pytest.MonkeyPatch, _trading_calendar_cache: Path
    ) -> None:
        _extend_calendar_to_2024(_trading_calendar_cache)
        bars = [_bar(START + timedelta(days=offset)) for offset in range(5)]
        monkeypatch.setattr(backtest_service, "load_bars", lambda *_: bars)
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "start_date": "2026-01-06",
                "end_date": "2026-01-08",
            }
        )
        _config, loaded, _instruments = backtest_service.load_inputs(spec)
        assert [bar.ts.date() for bar in loaded["rb"]] == [
            date(2026, 1, 6),
            date(2026, 1, 7),
            date(2026, 1, 8),
        ]

    def test_open_ended_start_filters_tail(
        self, monkeypatch: pytest.MonkeyPatch, _trading_calendar_cache: Path
    ) -> None:
        _extend_calendar_to_2024(_trading_calendar_cache)
        bars = [_bar(START + timedelta(days=offset)) for offset in range(5)]
        monkeypatch.setattr(backtest_service, "load_bars", lambda *_: bars)
        spec = BacktestJobSpec.from_dict(
            {"symbols": ["rb"], "start_date": "2026-01-08"}
        )
        _config, loaded, _instruments = backtest_service.load_inputs(spec)
        assert [bar.ts.date() for bar in loaded["rb"]] == [
            date(2026, 1, 8),
            date(2026, 1, 9),
        ]

    def test_empty_range_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bars = [_bar(START)]
        monkeypatch.setattr(backtest_service, "load_bars", lambda *_: bars)
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "start_date": "2026-02-01",
                "end_date": "2026-02-10",
            }
        )
        with pytest.raises(ValidationError, match="内无 day 历史数据"):
            backtest_service.load_inputs(spec)

    def test_single_bar_range_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bars = [_bar(START)]
        monkeypatch.setattr(backtest_service, "load_bars", lambda *_: bars)
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "start_date": "2026-01-05",
                "end_date": "2026-01-05",
            }
        )
        with pytest.raises(ValidationError, match="不足"):
            backtest_service.load_inputs(spec)


class TestClassicRollAdjust:
    """B-5：经典（内置）路径把请求口径写入 BacktestConfig，不再固定默认。"""

    def test_load_inputs_passes_roll_adjust(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bars = [_bar(START), _bar(START + timedelta(days=1))]
        monkeypatch.setattr(backtest_service, "load_bars", lambda *_: bars)
        spec = BacktestJobSpec.from_dict(
            {"symbols": ["rb"], "interval": "day", "roll_adjust": "difference"}
        )
        config, _loaded, _instruments = backtest_service.load_inputs(spec)
        assert config.roll_adjust == "difference"


class TestStrategyJobRollRange:
    """区间回测只执行/统计区间内换月，无区间保持全历史。"""

    CODE = '''
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.open("rb", "LONG", lots=1, reason="entry")
'''
    BASE = datetime(2026, 1, 5, 9, tzinfo=UTC)

    def _bars(self, interval_minutes: int, count: int) -> list[Bar]:
        return [
            Bar(
                symbol="rb",
                interval_minutes=interval_minutes,
                ts=self.BASE + timedelta(minutes=interval_minutes * index),
                open=Price(Decimal("3500")),
                high=Price(Decimal("3505")),
                low=Price(Decimal("3495")),
                close=Price(Decimal("3500")),
                volume=Quantity(Decimal("10")),
                open_interest=Quantity(ZERO),
            )
            for index in range(count)
        ]

    def _roll_payload(self) -> dict[str, list[dict[str, str]]]:
        def event(ts: str, old_price: str, new_price: str) -> dict[str, str]:
            return {
                "ts": ts,
                "old_contract": "rb2510",
                "new_contract": "rb2605",
                "old_price": old_price,
                "new_price": new_price,
            }

        return {
            "rb": [
                event("2025-12-20T09:30:00+00:00", "3400", "3500"),
                event("2026-01-05T09:30:00+00:00", "3500", "3510"),
                event("2026-01-10T09:30:00+00:00", "3510", "3520"),
            ]
        }

    def _run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        start: str | None = None,
        end: str | None = None,
        roll_adjust: str = "ratio",
    ) -> tuple[BacktestReport, list[RollEvent]]:
        (tmp_path / "roll_events.json").write_text(
            json.dumps(self._roll_payload()), encoding="utf-8"
        )
        bars_by_interval = {"15m": self._bars(15, 4), "1m": self._bars(1, 60)}
        monkeypatch.setattr(backtest_service, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(
            backtest_service, "load_bars", lambda _symbol, interval: bars_by_interval[interval]
        )
        monkeypatch.setattr(backtest_service, "load_contract_map", lambda: None)
        seen: list[RollEvent] = []
        self.adjust_modes: list[str] = []
        original_adjust = RollBook.adjust_bars

        def spy_adjust(
            book: RollBook, bars: list[Bar], *, mode: str = "ratio"
        ) -> list[Bar]:
            self.adjust_modes.append(mode)
            return original_adjust(book, bars, mode=mode)

        monkeypatch.setattr(RollBook, "adjust_bars", spy_adjust)

        def spy_roll_position(
            _self: StrategyRuntime, event: RollEvent
        ) -> RollPositionResult:
            # B-6：roll_position 返回结果对象；spy 只观测调用时点，返回
            # handled=0（空仓跳过语义）即可，不进入任何成交分支。
            seen.append(event)
            return RollPositionResult()

        monkeypatch.setattr(StrategyRuntime, "roll_position", spy_roll_position)
        raw: dict[str, object] = {
            "symbols": ["rb"],
            "strategy_code": self.CODE,
            "signal_intervals": ["15m"],
            "execution_interval": "1m",
            "roll_adjust": roll_adjust,
        }
        if start is not None:
            raw["start_date"] = start
        if end is not None:
            raw["end_date"] = end
        spec = BacktestJobSpec.from_dict(raw)
        report = backtest_service._run_strategy_job(  # noqa: SLF001 - 定向验证区间裁剪
            "run-roll-range",
            spec,
            cost_model=legacy_cost_model(),
            progress_callback=lambda _pct: None,
            cancel_check=lambda: False,
        )
        return report, seen

    def test_short_range_skips_rolls_outside_range(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        report, seen = self._run(
            tmp_path, monkeypatch, start="2026-01-05", end="2026-01-06"
        )
        in_range = datetime(2026, 1, 5, 9, 30, tzinfo=UTC)
        # 区间前换月不得在首根 bar 被批量执行
        assert [(event.ts, event.symbol) for event in seen] == [(in_range, "rb")]
        # 统计也只含区间内事件
        assert report.config["roll_count"] == 1
        assert [row["ts"] for row in report.config["roll_events"]] == [in_range.isoformat()]

    def test_uppercase_event_key_matches_lowercase_symbol(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-2：事件 key 大写 RB、用户 symbol 小写 rb，CODE 作业也必须命中。

        报告三态（roll_count/has_symbols）走 ``RollBook.stats/has_symbol`` 的
        大小写兜底；roll_events 的 symbol 必须是用户 symbol，而不是事件文件
        原始大写 key。
        """
        payload = self._roll_payload()
        payload["RB"] = payload.pop("rb")
        monkeypatch.setattr(self, "_roll_payload", lambda: payload)
        report, seen = self._run(
            tmp_path, monkeypatch, start="2026-01-05", end="2026-01-06"
        )

        in_range = datetime(2026, 1, 5, 9, 30, tzinfo=UTC)
        # 进入 job 的换月事件 symbol 必须是回测实际 symbol（rb），不是 RB key。
        assert [(event.ts, event.symbol) for event in seen] == [(in_range, "rb")]
        assert report.config["roll_count"] == 1
        assert report.config["roll_status"] == "APPLIED"
        assert [row["symbol"] for row in report.config["roll_events"]] == ["rb"]

    def test_no_range_keeps_full_roll_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        report, seen = self._run(tmp_path, monkeypatch)
        assert report.config["roll_count"] == 3
        assert len(report.config["roll_events"]) == 3
        # 无区间时仍按原逻辑执行首根 bar 前的换月；区间后事件不在时间轴内
        assert [(event.ts, event.symbol) for event in seen] == [
            (datetime(2025, 12, 20, 9, 30, tzinfo=UTC), "rb"),
            (datetime(2026, 1, 5, 9, 30, tzinfo=UTC), "rb"),
        ]

    def test_code_report_and_engine_follow_requested_roll_adjust(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-5：CODE 作业不再硬编码 ratio；引擎调整口径与报告同步。"""
        report, _seen = self._run(
            tmp_path, monkeypatch, roll_adjust="difference"
        )
        assert report.config["roll_adjust"] == "difference"
        # 只要引擎仍硬编码 ratio，这里会捕获到 ratio → 用例失败。
        assert self.adjust_modes == ["difference"]

    def test_code_cost_report_sums_roll_order_fills(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CODE 报告 roll_cost 按换月 order_id 从 trade_log 汇总（不重复计合计）。"""
        payload = self._roll_payload()
        # 首根 15m 信号下一根 bar 才建仓，换月挪到 09:40 确保已有持仓。
        payload["rb"][1]["ts"] = "2026-01-05T09:40:00+00:00"
        (tmp_path / "roll_events.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

        def bars(interval: int, count: int) -> list[Bar]:
            return [
                Bar(
                    symbol="rb",
                    interval_minutes=interval,
                    ts=self.BASE + timedelta(minutes=interval * index),
                    open=Price(Decimal("3500")),
                    high=Price(Decimal("3505")),
                    low=Price(Decimal("3495")),
                    close=Price(Decimal("3500")),
                    volume=Quantity(Decimal("10")),
                    contract="rb2510",
                )
                for index in range(count)
            ]

        bars_by_interval = {"15m": bars(15, 4), "1m": bars(1, 60)}
        monkeypatch.setattr(backtest_service, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(
            backtest_service, "load_bars", lambda _symbol, interval: bars_by_interval[interval]
        )
        monkeypatch.setattr(backtest_service, "load_contract_map", lambda: None)
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "strategy_code": self.CODE,
                "signal_intervals": ["15m"],
                "execution_interval": "1m",
            }
        )
        # 不替换 roll_position：走真实换月成交（ROLL-C-/ROLL-O- 落 trade_log）。
        report = backtest_service._run_strategy_job(  # noqa: SLF001 - 定向验证报告分项
            "run-roll-cost",
            spec,
            cost_model=legacy_cost_model(),
            progress_callback=lambda _pct: None,
            cancel_check=lambda: False,
        )
        cost = report.config["cost"]
        assert isinstance(cost, dict)
        # roll_cost 只含换月两腿（ROLL-C-/ROLL-O-），commission_total 是全部成交。
        roll_trades = [
            trade
            for trade in report.trades
            if str(trade.get("order_id", "")).startswith(("ROLL-C-", "ROLL-O-"))
        ]
        assert roll_trades and {str(t.get("order_id", ""))[:6] for t in roll_trades} == {
            "ROLL-C",
            "ROLL-O",
        }
        assert Decimal(str(cost["roll_cost"])) == sum(
            (Decimal(str(trade["commission"])) for trade in roll_trades),
            Decimal("0"),
        )
        assert Decimal(str(cost["commission_total"])) == sum(
            (Decimal(str(trade["commission"])) for trade in report.trades),
            Decimal("0"),
        )


class TestEquityStore:
    def test_roundtrip(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backtest_store, "BACKTEST_ROOT", tmp_path)
        points = [
            (START + timedelta(days=i), Decimal(str(1000 + i)))
            for i in range(3)
        ]
        path = backtest_store.save_equity_curve("bt-test", points)
        assert path is not None and path.exists()
        loaded = backtest_store.load_equity_curve("bt-test", max_points=100)
        assert len(loaded) == 3
        assert loaded[0]["equity"] == "1000"
        assert loaded[-1]["equity"] == "1002"

    def test_downsample_keeps_last(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backtest_store, "BACKTEST_ROOT", tmp_path)
        points = [(START + timedelta(minutes=i), Decimal(str(i))) for i in range(100)]
        backtest_store.save_equity_curve("bt-test", points)
        loaded = backtest_store.load_equity_curve("bt-test", max_points=10)
        assert len(loaded) == 10
        assert loaded[-1]["equity"] == "99"


class TestDfToBars:
    def test_nan_metadata_overridden(self) -> None:
        frame = pd.DataFrame(
            [
                {
                    "symbol": None,
                    "interval_minutes": None,
                    "ts": START,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.5,
                    "volume": 10.0,
                    "open_interest": float("nan"),
                    "contract": None,
                }
            ]
        )
        bars = df_to_bars(frame, symbol="rb", interval_minutes=5)
        assert len(bars) == 1
        assert bars[0].symbol == "rb"
        assert bars[0].interval_minutes == 5
        assert bars[0].contract == ""
        assert bars[0].open_interest == 0


class TestContractMap:
    def test_contract_for_and_roll_days(self) -> None:
        from datetime import date

        from futures_trading.trading.infrastructure.market_data.contract_chain import MainContractMap

        mapping = MainContractMap(
            {
                "rb": {
                    "2026-01-05": "rb2605",
                    "2026-01-06": "rb2605",
                    "2026-01-07": "rb2610",
                    "2026-01-08": "rb2610",
                }
            }
        )
        assert mapping.contract_for("rb", date(2026, 1, 5)) == "rb2605"
        assert mapping.contract_for("rb", date(2026, 1, 6)) == "rb2605"
        assert mapping.contract_for("rb", date(2026, 1, 7)) == "rb2610"
        assert mapping.roll_days("rb") == [date(2026, 1, 5), date(2026, 1, 7)]

    def test_bad_contract_ignored(self) -> None:
        from datetime import date

        from futures_trading.trading.infrastructure.market_data.contract_chain import MainContractMap

        mapping = MainContractMap({"rb": {"2026-01-05": "RBL8", "2026-01-06": "rb2610"}})
        assert mapping.contract_for("rb", date(2026, 1, 5)) is None
        assert mapping.contract_for("rb", date(2026, 1, 6)) == "rb2610"

    def test_datetime_uses_trading_day_for_night_session(self) -> None:
        """夜盘 21:00 属于下一交易日，不能按自然日映射旧合约。"""
        from futures_trading.trading.infrastructure.market_data.contract_chain import MainContractMap

        mapping = MainContractMap(
            {
                "rb": {
                    "2026-01-05": "rb2605",
                    "2026-01-06": "rb2610",
                }
            }
        )
        assert mapping.contract_for("rb", datetime(2026, 1, 5, 20, 59)) == "rb2605"
        assert mapping.contract_for("rb", datetime(2026, 1, 5, 21, 0)) == "rb2610"
        assert mapping.contract_for("rb", datetime(2026, 1, 6, 9, 0)) == "rb2610"

    def test_datetime_weekend_dawn_maps_next_trading_day(self) -> None:
        """周六凌晨延续周五夜盘，归属下周一。"""
        from futures_trading.trading.infrastructure.market_data.contract_chain import MainContractMap

        mapping = MainContractMap(
            {
                "rb": {
                    "2026-01-05": "rb2605",
                    "2026-01-06": "rb2610",
                    "2026-01-12": "rb2615",
                }
            }
        )
        assert mapping.contract_for("rb", datetime(2026, 1, 10, 2, 30)) == "rb2615"

    def test_no_mapping_returns_none_and_strict_coverage(self) -> None:
        from futures_trading.trading.infrastructure.market_data.contract_chain import MainContractMap

        mapping = MainContractMap({"rb": {"2026-01-05": "rb2605"}})
        assert mapping.contract_for("rb", date(2026, 1, 2)) is None
        assert mapping.contract_for("cu", date(2026, 1, 5)) is None
        assert mapping.has_mapping("rb", date(2026, 1, 5)) is True
        assert mapping.has_mapping("rb", date(2026, 1, 6)) is False


class TestRecoverOrphanPending:
    """F-15：PG PENDING 但 Redis 队列无消息的孤儿任务必须在启动时接管。"""

    async def _seed(self, db, run_id: str, *, created_at: datetime, **kwargs) -> None:
        from futures_trading.trading.infrastructure.persistence.models import BacktestRun

        async with db.session() as session:
            session.add(
                BacktestRun(
                    run_id=run_id,
                    strategy_id="TREND_ATR",
                    param_version=1,
                    universe=["rb"],
                    interval_minutes=1440,
                    start_date=created_at,
                    end_date=created_at,
                    status="PENDING",
                    created_at=created_at,
                    request={"symbols": ["rb"], "interval": "day"},
                    **kwargs,
                )
            )

    async def test_recovers_only_stale_unquoted_pending(
        self, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from futures_trading.trading.application.strategy.backtest import backtest_service as service

        monkeypatch.setattr(service, "database", db)
        now = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
        old = now - timedelta(minutes=120)
        await self._seed(db, "orphan", created_at=old)
        await self._seed(db, "queued", created_at=old)
        await self._seed(db, "fresh", created_at=now)
        await self._seed(db, "cancelled", created_at=old, cancel_requested=True)

        requeue = await service.recover_pending_not_queued(
            queued={"queued"}, now=now
        )
        assert requeue == ["orphan"]

        from sqlalchemy import select

        from futures_trading.trading.infrastructure.persistence.models import BacktestRun

        async with db.session() as session:
            rows = {
                row.run_id: row
                for row in (await session.execute(select(BacktestRun))).scalars().all()
            }
        assert rows["orphan"].status == "PENDING"
        assert rows["orphan"].retry_count == 1
        assert "未入队" in (rows["orphan"].error or "")
        assert rows["queued"].retry_count == 0
        assert rows["fresh"].retry_count == 0
        assert rows["cancelled"].status == "CANCELLED"

    async def test_retry_limit_marks_failed(
        self, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from futures_trading.trading.application.strategy.backtest import backtest_service as service

        monkeypatch.setattr(service, "database", db)
        now = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
        await self._seed(
            db,
            "exhausted",
            created_at=now - timedelta(minutes=120),
            retry_count=service.MAX_RETRIES,
        )
        assert await service.recover_pending_not_queued(queued=set(), now=now) == []

        from sqlalchemy import select

        from futures_trading.trading.infrastructure.persistence.models import BacktestRun

        async with db.session() as session:
            row = (
                await session.execute(
                    select(BacktestRun).where(BacktestRun.run_id == "exhausted")
                )
            ).scalar_one()
        assert row.status == "FAILED"


class TestBacktestTradeCostPersistence:
    """RC-C2：真实回测成交写 slippage_cost/fee_detail；旧/缺失值为 NULL。"""

    async def _seed_run(self, db) -> None:
        from futures_trading.trading.infrastructure.persistence.models import BacktestRun

        now = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
        async with db.session() as session:
            session.add(
                BacktestRun(
                    run_id="bt-cost-persist",
                    strategy_id="TREND_ATR",
                    param_version=1,
                    universe=["rb"],
                    interval_minutes=1440,
                    start_date=now,
                    end_date=now,
                    status="RUNNING",
                    request={"symbols": ["rb"], "interval": "day"},
                )
            )

    async def test_real_backtest_trades_persist_cost_detail(
        self, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sqlalchemy import select

        from futures_trading.common.instrument_registry import get_instrument
        from futures_trading.trading.application.strategy.backtest import backtest_service as service
        from futures_trading.trading.application.strategy.backtest.runner import run_backtest
        from futures_trading.trading.infrastructure.persistence.models import BacktestTrade
        from tests.application.test_runner import make_config, synthesize

        await self._seed_run(db)
        monkeypatch.setattr(service, "database", db)
        report = run_backtest(
            make_config(),
            {"rb": synthesize("rb")},
            {"rb": get_instrument("rb")},
            run_id="bt-cost-persist",
        )
        assert report.trades
        await service.finish_run("bt-cost-persist", report)

        async with db.session() as session:
            rows = list((await session.execute(select(BacktestTrade))).scalars().all())
        assert rows
        for row in rows:
            assert row.slippage_cost is not None
            assert isinstance(row.fee_detail, dict)
            assert row.fee_detail["commission_mode"] == "PER_LOT"
            assert "exchange_fee" in row.fee_detail
            assert "min_applied" in row.fee_detail
            assert row.fee_detail["close_bucket"] in (None, "TODAY", "YESTERDAY")

    async def test_trades_without_cost_detail_stay_null(
        self, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """旧报告/测试夹具无字段：DB 保持 NULL，不用 0 冒充。"""
        from sqlalchemy import select

        from futures_trading.trading.application.strategy.backtest import backtest_service as service
        from futures_trading.trading.infrastructure.persistence.models import BacktestTrade

        await self._seed_run(db)
        monkeypatch.setattr(service, "database", db)
        report = BacktestReport(
            run_id="bt-cost-persist",
            config={"cost": {}},
            metrics={},
            trades=[
                {
                    "symbol": "rb",
                    "contract": "rb2701",
                    "direction": "LONG",
                    "offset": "OPEN",
                    "quantity": "1",
                    "price": "3000",
                    "commission": "1",
                    "pnl": None,
                    "ts": datetime(2026, 11, 10, 9, 0).isoformat(),
                }
            ],
        )
        await service.finish_run("bt-cost-persist", report)

        async with db.session() as session:
            row = (await session.execute(select(BacktestTrade))).scalar_one()
        assert row.slippage_cost is None
        assert row.fee_detail is None
        assert row.commission == Decimal("1")
