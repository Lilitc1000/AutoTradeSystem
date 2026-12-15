"""tq_stream 秒级 1m forming（ATS_TICK_FORMING）与 final 落盘纪律测试。

覆盖：
- quote → Tick 转换（时间/价格字段缺失 fail-closed）；
- tick 聚合 1s forming（每轮每品种最多一条、内容不变不重发、final 水位守卫）；
- 1m final 仍以 TQ kline 为准（emit_forming=False 时不出 forming）；
- 批量 append_bars 幂等；
- 启动水位从 Parquet 恢复并补 pause/重启缺口（时区逆变换）；
- 86 品种合成压测与离线 replay（不依赖开盘/网络）。
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from futures_trading.common.market_data_dto import Bar, Tick
from futures_trading.common.types import Price, Quantity
from futures_trading.processes.tick_final import (
    TickFinalState,
    _is_session_last_bar,
)
from futures_trading.processes.tq_bar_format import (
    _bar_from_row,
    _bar_payload,
    _payload_from_bar,
    _quote_tick,
    _to_beijing,
)
from futures_trading.processes.tq_persist import (
    _collect_forming_bars,
    _collect_persist_rows,
    _queue_persist_bars,
    _recent_session_end,
)
from futures_trading.processes.tq_stream import _clear_tick_gap_on_tq_final
from futures_trading.processes.tq_watermark import (
    _load_watermarks,
    _watermark_from_parquet,
)
from futures_trading.trading.infrastructure.market_data import parquet_store
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    MultiIntervalAggregator,
    interval_name,
)
from futures_trading.trading.infrastructure.market_data.bar_aggregator import BarAggregator
from tests.support.tick_bars import make_minute_bar as _minute_bar
from tests.support.tick_bars import make_tick as _tick

T0 = datetime(2026, 11, 10, 9, 0, 0)


def _quote(ts: str, last: object = 3500.0, volume: object = 1000, oi: object = 500) -> SimpleNamespace:
    """TQSDK Quote 替身：datetime 是北京时间字符串（与 kline 纳秒纪元不同）。"""
    return SimpleNamespace(
        datetime=ts,
        last_price=last,
        volume=volume,
        open_interest=oi,
        underlying_symbol="SHFE.rb2701",
    )


def _kl_ns(pairs: list[tuple[str, float]]) -> pd.DataFrame:
    """按北京时间构造 tqsdk 真实格式的 kline（datetime=UTC 纳秒纪元）。"""
    return pd.DataFrame(
        {
            "datetime": [pd.Timestamp(ts, tz="Asia/Shanghai").tz_convert("UTC").value for ts, _ in pairs],
            "open": [close - 5 for _, close in pairs],
            "high": [close + 5 for _, close in pairs],
            "low": [close - 10 for _, close in pairs],
            "close": [close for _, close in pairs],
            "volume": [100.0 for _ in pairs],
            "close_oi": [12345.0 for _ in pairs],
        }
    )


def _row_at(bar_ts: str, close: float) -> pd.Series:
    return _kl_ns([(bar_ts, close)]).iloc[0]


def _beijing_hhmm(value: object) -> str:
    """TQ 原始 UTC 纳秒纪元 → 北京 HH:MM（行 Series 的 datetime 是 float，先取整）。"""
    return pd.Timestamp(int(value), tz="UTC").tz_convert("Asia/Shanghai").strftime("%H:%M")


class TestQuoteTick:
    def test_maps_quote_to_tick_with_beijing_time_and_oi(self) -> None:
        tick = _quote_tick(_quote("2026-11-10 09:03:12.500000", last=3505.0, volume=1200, oi=520), "rb")
        assert tick is not None
        assert tick.ts == datetime(2026, 11, 10, 9, 3, 12, 500000)
        assert Decimal(str(tick.last_price)) == Decimal("3505")
        assert Decimal(str(tick.volume)) == Decimal("1200")
        assert Decimal(str(tick.open_interest)) == Decimal("520")

    def test_missing_or_invalid_fields_return_none(self) -> None:
        assert _quote_tick(_quote(""), "rb") is None
        assert _quote_tick(_quote("2026-11-10 09:03:12", last=None), "rb") is None
        assert _quote_tick(_quote("2026-11-10 09:03:12", last=float("nan")), "rb") is None
        assert _quote_tick(_quote("not-a-time", last=3500.0), "rb") is None
        # 空串/非数字不得让 Decimal 异常冒泡（否则 tq_stream 主循环退出）
        assert _quote_tick(_quote("2026-11-10 09:03:12", last=""), "rb") is None
        assert _quote_tick(_quote("2026-11-10 09:03:12", last="not-a-number"), "rb") is None
        # 同类数值字段同样按无效丢弃
        assert _quote_tick(_quote("2026-11-10 09:03:12", volume="bad"), "rb") is None


class TestSecondLevelForming:
    def test_1s_forming_tracks_ohlcv_and_oi(self) -> None:
        agg = BarAggregator("rb", 1)
        agg.on_tick(_tick(T0, "3500", volume=1000, oi=500))
        first = _collect_forming_bars({"rb": agg}, {}, {})
        assert len(first) == 1
        symbol, bar = first[0]
        assert symbol == "rb"
        assert bar.ts == T0
        assert bar.final is False
        assert (bar.open, bar.high, bar.low, bar.close) == (
            Price(Decimal("3500")),
            Price(Decimal("3500")),
            Price(Decimal("3500")),
            Price(Decimal("3500")),
        )
        assert Decimal(str(bar.volume)) == Decimal("0")
        assert Decimal(str(bar.open_interest)) == Decimal("500")

        # 下一秒价格/量/持仓变化 → 同一分钟 forming 更新
        agg.on_tick(_tick(T0 + timedelta(seconds=1), "3510", volume=1004, oi=508))
        _, second = _collect_forming_bars({"rb": agg}, {}, {})[0]
        assert second.ts == T0
        assert Decimal(str(second.close)) == Decimal("3510")
        assert Decimal(str(second.high)) == Decimal("3510")
        assert Decimal(str(second.volume)) == Decimal("4")
        assert Decimal(str(second.open_interest)) == Decimal("508")

    def test_unchanged_forming_is_not_republished_every_second(self) -> None:
        agg = BarAggregator("rb", 1)
        agg.on_tick(_tick(T0, "3500", volume=1000, oi=500))
        signatures: dict[str, tuple] = {}
        assert len(_collect_forming_bars({"rb": agg}, {}, signatures)) == 1
        # 同一 tick 重复喂入（未变化）：不重复发布
        agg.on_tick(_tick(T0, "3500", volume=1000, oi=500))
        assert _collect_forming_bars({"rb": agg}, {}, signatures) == []
        # 价格变化：再次发布
        agg.on_tick(_tick(T0 + timedelta(seconds=2), "3502", volume=1001, oi=501))
        assert len(_collect_forming_bars({"rb": agg}, {}, signatures)) == 1

    def test_forming_never_overrides_final_of_same_ts(self) -> None:
        """TQ final 之后迟到 tick 的 forming 必须被水位挡住。"""
        agg = BarAggregator("rb", 1)
        agg.on_tick(_tick(T0, "3500", volume=1000, oi=500))
        assert _collect_forming_bars({"rb": agg}, {"rb": T0}, {}) == []
        # 下一分钟仍可发布
        agg.on_tick(_tick(T0 + timedelta(minutes=1), "3510", volume=1100, oi=510))
        out = _collect_forming_bars({"rb": agg}, {"rb": T0}, {})
        assert len(out) == 1
        assert out[0][1].ts == T0 + timedelta(minutes=1)

    def test_payload_carries_final_false_and_contract(self) -> None:
        agg = BarAggregator("rb", 1)
        agg.on_tick(_tick(T0, "3500", volume=1000, oi=500))
        _, bar = _collect_forming_bars({"rb": agg}, {}, {})[0]
        payload = _payload_from_bar(bar, "rb2701")
        assert payload["final"] is False
        assert payload["interval_minutes"] == 1
        assert payload["ts"] == T0.isoformat()
        assert payload["contract"] == "rb2701"
        assert payload["open_interest"] == "500"


class TestFinalComesFromTqKline:
    def test_emit_forming_disabled_returns_only_final(self) -> None:
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        last_final: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")
        kl = _kl_ns([("2026-11-10 09:00", 3500.0), ("2026-11-10 09:01", 3501.0)])

        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            now=T0 + timedelta(seconds=30),
            minutes=1,
            emit_forming=False,
        )
        assert [(int(r["datetime"]), final) for r, final in rows] == [(int(kl["datetime"].iloc[0]), True)]
        assert last_final[key] == str(kl["datetime"].iloc[0])

    def test_next_kline_finalizes_previous_bar(self) -> None:
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        last_final: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")
        kl = _kl_ns([("2026-11-10 09:00", 3500.0), ("2026-11-10 09:01", 3501.0)])
        _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            now=T0 + timedelta(seconds=30),
            minutes=1,
            emit_forming=False,
        )
        kl2 = _kl_ns(
            [
                ("2026-11-10 09:00", 3500.0),
                ("2026-11-10 09:01", 3505.0),
                ("2026-11-10 09:02", 3502.0),
            ]
        )
        rows = _collect_persist_rows(
            kl2,
            force=False,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            minutes=1,
            emit_forming=False,
        )
        assert [int(r["datetime"]) for r, final in rows if final] == [int(kl2["datetime"].iloc[1])]
        assert float(rows[0][0]["close"]) == 3505.0


class TestBatchAppendIdempotent:
    def test_batch_append_once_and_repeat_is_idempotent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        bars = [
            _bar_from_row(_row_at("2026-11-10 09:00", 3500.0), "rb", 1, "rb2701"),
            _bar_from_row(_row_at("2026-11-10 09:01", 3501.0), "rb", 1, "rb2701"),
            _bar_from_row(_row_at("2026-11-10 09:02", 3502.0), "rb", 1, "rb2701"),
        ]
        assert parquet_store.append_bars(bars, "rb", "1m") == 3
        assert parquet_store.append_bars(bars, "rb", "1m") == 0

        df = pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet")
        assert len(df) == 3
        assert list(pd.to_datetime(df["ts"]).dt.strftime("%H:%M:%S")) == [
            "09:00:00",
            "09:01:00",
            "09:02:00",
        ]

    def test_final_overwrites_same_ts_value(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """同 ts 后到的 final 覆盖先前值（append_bars keep=last）。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        early = _bar_from_row(_row_at("2026-11-10 09:01", 3501.0), "rb", 1, "rb2701")
        final = _bar_from_row(_row_at("2026-11-10 09:01", 3509.0), "rb", 1, "rb2701")
        parquet_store.append_bars([early], "rb", "1m")
        parquet_store.append_bars([final], "rb", "1m")
        df = pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet")
        assert len(df) == 1
        assert float(df.iloc[0]["close"]) == 3509.0

    def test_write_failure_logs_warning_and_returns_zero(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """落盘异常不得冒泡：返回 0 且留 WARNING（调用方/巡检据此发现缺口）。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)

        def _boom(_bars: list[object]) -> pd.DataFrame:
            raise OSError("disk full")

        monkeypatch.setattr(parquet_store, "bars_to_df", _boom)
        bar = _bar_from_row(_row_at("2026-11-10 09:00", 3500.0), "rb", 1, "rb2701")
        with caplog.at_level("WARNING", logger=parquet_store.__name__):
            assert parquet_store.append_bars([bar], "rb", "1m") == 0
        assert "parquet 增量落盘失败" in caplog.text
        assert not (tmp_path / "bars" / "1m" / "rb.parquet").exists()


class TestStartupWatermark:
    def test_watermark_is_converted_back_to_tq_epoch_coordinates(self) -> None:
        """Parquet 北京 naive ts → UTC 纳秒纪元（与 TQ kline datetime 同坐标）。"""
        beijing = datetime(2026, 11, 10, 9, 2)
        expected = pd.Timestamp("2026-11-10 09:02", tz="Asia/Shanghai").tz_convert("UTC").value
        assert _watermark_from_parquet(beijing) == str(expected)

    def test_latest_ts_reads_last_row_group(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """大文件只读最后一个 row group：水位必须来自最新一根。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        bars = [_bar_from_row(_row_at(f"2026-11-10 09:0{m}", 3500.0 + m), "rb", 1, "rb2701") for m in range(3)]
        path = tmp_path / "bars" / "1m" / "rb.parquet"
        path.parent.mkdir(parents=True)
        # 每行一个 row group，强制“最后组”与“第 0 组”不同
        parquet_store.bars_to_df(bars).to_parquet(path, index=False, row_group_size=1)
        assert parquet_store.latest_ts("rb", "1m") == datetime(2026, 11, 10, 9, 2)

    def test_restart_backfills_gap_from_parquet_watermark(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        # 停机前已落盘 09:00-09:02 三根；最后一根模拟旧版 forming 的近似值
        old = [_bar_from_row(_row_at(f"2026-11-10 09:0{m}", 3500.0 + m), "rb", 1, "rb2701") for m in range(3)]
        old[-1] = _bar_from_row(_row_at("2026-11-10 09:02", 9999.0), "rb", 1, "rb2701")
        parquet_store.append_bars(old, "rb", "1m")

        klines = {("rb", "1m"): object()}
        watermarks = _load_watermarks(klines)
        assert list(watermarks) == [("rb", "1m")]
        # 水位故意回退一个周期（09:01），让 09:02 被 TQ 定稿值覆盖
        assert watermarks[("rb", "1m")] == _watermark_from_parquet(datetime(2026, 11, 10, 9, 1))

        # 重启后 TQ 序列已推进到 09:05（完成）+ 09:06（forming）
        kl = _kl_ns([(f"2026-11-10 09:0{m}", 3500.0 + m) for m in range(7)])
        last_forming: dict[tuple[str, str], str] = {}
        last_final: dict[tuple[str, str], str] = {}
        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=watermarks,
            last_forming_ts=last_forming,
            key=("rb", "1m"),
            last_final_ts=last_final,
            now=T0 + timedelta(minutes=6),
            minutes=1,
            emit_forming=False,
        )
        assert [_beijing_hhmm(r["datetime"]) for r, final in rows if final] == [
            "09:02",
            "09:03",
            "09:04",
            "09:05",
        ]

        # 批量补写后：09:00-09:05 连续，无 forming 根
        new_bars = [_bar_from_row(row, "rb", 1, "rb2701") for row, final in rows if final]
        parquet_store.append_bars(new_bars, "rb", "1m")
        df = pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet")
        assert list(pd.to_datetime(df["ts"]).dt.strftime("%H:%M")) == [
            "09:00",
            "09:01",
            "09:02",
            "09:03",
            "09:04",
            "09:05",
        ]
        # 旧 forming 的 9999 被 TQ 定稿值 3502 覆盖，而不是保留污染值
        assert float(df.iloc[2]["close"]) == 3502.0

    def test_first_start_without_history_writes_last_closed_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        assert _load_watermarks({("rb", "1m"): object()}) == {}

        kl = _kl_ns([(f"2026-11-10 09:0{m}", 3500.0 + m) for m in range(6)])
        rows = _collect_persist_rows(
            kl,
            force=False,
            last_closed_ts={},
            last_forming_ts={},
            key=("rb", "1m"),
            last_final_ts={},
            minutes=1,
            emit_forming=False,
        )
        assert [_beijing_hhmm(r["datetime"]) for r, final in rows if final] == ["09:04"]

    def test_pause_resume_replay_fills_contiguous_bars(self) -> None:
        """离线 replay：pause 跨 3 分钟，resume 后按水位补齐中间 final。"""
        key = ("rb", "1m")
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        last_final: dict[tuple[str, str], str] = {}

        kl = _kl_ns([("2026-11-10 09:00", 3500.0), ("2026-11-10 09:01", 3501.0)])
        _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            now=T0 + timedelta(seconds=30),
            minutes=1,
            emit_forming=False,
        )
        # resume：序列一次推进多根
        resumed = _kl_ns([(f"2026-11-10 09:0{m}", 3500.0 + m) for m in range(6)])
        rows = _collect_persist_rows(
            resumed,
            force=False,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            minutes=1,
            emit_forming=False,
        )
        assert [int(r["datetime"]) for r, _ in rows] == [int(resumed["datetime"].iloc[m]) for m in range(1, 5)]


class TestSynthetic86Scale:
    def test_86_symbols_1s_forming_and_collect(self) -> None:
        """86 品种 × 60 秒合成 tick：每轮每品种一条 forming，内容正确。"""
        symbols = [f"s{i:02d}" for i in range(86)]
        aggs = {symbol: BarAggregator(symbol, 1) for symbol in symbols}
        start = time.perf_counter()
        rounds = 60
        for sec in range(rounds):
            ts = T0 + timedelta(seconds=sec)
            for index, symbol in enumerate(symbols):
                price = Decimal(3000 + index + sec % 7)
                aggs[symbol].on_tick(
                    Tick(
                        symbol=symbol,
                        ts=ts,
                        last_price=Price(price),
                        volume=Quantity(Decimal(1000 + sec)),
                        open_interest=Quantity(Decimal(500 + sec)),
                    )
                )
            out = _collect_forming_bars(aggs, {}, {})
            assert len(out) == 86

        elapsed = time.perf_counter() - start
        # 共享 CI 上 perf_counter 会受调度抖动影响，阈值放宽到 30s（只防
        # “退化到不可用”的级别，不作为精确性能基线）
        assert elapsed < 30, f"86×{rounds} forming 过慢：{elapsed:.2f}s"
        _, last_bar = _collect_forming_bars(
            aggs,
            {},
            {},
        )[0]
        # 首秒价格 3000+idx+0；sec%7 在 0..59 循环，峰值 6 出现在 sec=55
        # （末秒 sec=59 → 59%7=3），故 high 取循环峰值而非末秒值
        assert last_bar.ts == T0
        assert Decimal(str(last_bar.high)) == Decimal(3000 + 6)
        assert Decimal(str(last_bar.volume)) == Decimal(59)

    def test_86_symbols_forming_skips_after_final(self) -> None:
        symbols = [f"s{i:02d}" for i in range(86)]
        aggs = {symbol: BarAggregator(symbol, 1) for symbol in symbols}
        for index, symbol in enumerate(symbols):
            aggs[symbol].on_tick(_tick(T0, str(3000 + index), volume=1000 + index, oi=500 + index))
        last_final = {symbol: T0 for symbol in symbols}
        assert _collect_forming_bars(aggs, last_final, {}) == []


class TestTimestampAlignment:
    def test_float_epoch_rounds_back_to_whole_minute(self) -> None:
        """tqsdk float64 纳秒纪元（ulp≈256ns）不得让同一分钟变成两个 ts。"""
        ns = pd.Timestamp("2026-11-10 09:01", tz="Asia/Shanghai").tz_convert("UTC").value
        assert _to_beijing(float(ns)) == _to_beijing(int(ns)) == datetime(2026, 11, 10, 9, 1)

    def test_final_and_forming_payload_ts_identical(self) -> None:
        key = ("rb", "1m")
        kl = _kl_ns([("2026-11-10 09:00", 3500.0), ("2026-11-10 09:01", 3501.0)])
        rows = _collect_persist_rows(
            kl,
            force=False,
            last_closed_ts={},
            last_forming_ts={},
            key=key,
            last_final_ts={},
            minutes=1,
            emit_forming=False,
        )
        final_payload = _bar_payload(rows[0][0], "rb", 1, "rb2701", final=True)

        agg = BarAggregator("rb", 1)
        agg.on_tick(_tick(T0, "3500", volume=1000, oi=500))
        _, forming = _collect_forming_bars({"rb": agg}, {}, {})[0]
        forming_payload = _payload_from_bar(forming, "rb2701")

        assert final_payload["ts"] == forming_payload["ts"] == "2026-11-10T09:00:00"


class TestSessionEndDetection:
    def test_commodity_day_lunch_and_small_break(self) -> None:
        assert _is_session_last_bar("rb", datetime(2026, 11, 10, 10, 14))
        assert not _is_session_last_bar("rb", datetime(2026, 11, 10, 10, 0))
        assert _is_session_last_bar("rb", datetime(2026, 11, 10, 11, 29))
        assert not _is_session_last_bar("rb", datetime(2026, 11, 10, 11, 28))
        assert _is_session_last_bar("rb", datetime(2026, 11, 10, 14, 59))
        assert not _is_session_last_bar("rb", datetime(2026, 11, 10, 12, 0))

    def test_night_close_tiers_and_friday_cross_midnight(self) -> None:
        assert _is_session_last_bar("rb", datetime(2026, 11, 10, 22, 59))
        assert _is_session_last_bar("cu", datetime(2026, 11, 11, 0, 59))
        assert _is_session_last_bar("ag", datetime(2026, 11, 11, 2, 29))
        # 周五夜盘跨周六凌晨：仍由周五 anchor 覆盖，不能因周六 weekday>=5 漏判
        assert _is_session_last_bar("cu", datetime(2026, 11, 14, 0, 59))
        assert _is_session_last_bar("ag", datetime(2026, 11, 14, 2, 29))

    def test_treasury_and_index_close(self) -> None:
        assert _is_session_last_bar("T", datetime(2026, 11, 10, 15, 14))
        assert not _is_session_last_bar("T", datetime(2026, 11, 10, 14, 59))
        assert _is_session_last_bar("IF", datetime(2026, 11, 10, 14, 59))

    def test_recent_session_end_only_after_actual_close(self) -> None:
        assert _recent_session_end("rb", datetime(2026, 11, 10, 11, 29, 59)) is None
        assert _recent_session_end("rb", datetime(2026, 11, 10, 11, 30, 1)) == datetime(2026, 11, 10, 11, 30)
        assert _recent_session_end("ag", datetime(2026, 11, 11, 2, 30, 5)) == datetime(2026, 11, 11, 2, 30)
        # 午休中段没有刚结束的 session，不得反复 flush
        assert _recent_session_end("rb", datetime(2026, 11, 10, 12, 0)) is None


class TestTickFinalDedup:
    def test_tick_final_only_at_session_end_and_idempotent(self) -> None:
        state = TickFinalState()
        mid = _minute_bar(datetime(2026, 11, 10, 11, 28))
        last = _minute_bar(datetime(2026, 11, 10, 11, 29))
        assert not state.should_emit(mid)
        assert state.should_emit(last)
        state.mark_emitted(last)
        assert not state.should_emit(last)

    def test_tq_final_first_blocks_tick_flush(self) -> None:
        state = TickFinalState()
        state.note_tq_final(_minute_bar(datetime(2026, 11, 10, 14, 59), 3505))
        assert not state.should_emit(_minute_bar(datetime(2026, 11, 10, 14, 59), 3500))

    def test_tq_final_late_conflict_returns_tick_bar(self) -> None:
        ts = datetime(2026, 11, 10, 14, 59)
        tick_bar = _minute_bar(ts, 3500, volume=10)
        state = TickFinalState()
        state.mark_emitted(tick_bar)
        prior = state.note_tq_final(_minute_bar(ts, 3505, volume=12))
        assert prior is tick_bar

    def test_tq_final_late_same_values_has_no_conflict(self) -> None:
        ts = datetime(2026, 11, 10, 14, 59)
        state = TickFinalState()
        state.mark_emitted(_minute_bar(ts))
        assert state.note_tq_final(_minute_bar(ts)) is None

    def test_no_trade_symbol_does_not_emit_stale_bucket(self) -> None:
        agg = BarAggregator("rb", 1)
        assert agg.flush() is None
        # 上午有成交、收盘前无成交：flush 只能返回旧桶，不能当收盘末根
        agg.on_tick(_tick(datetime(2026, 11, 10, 9, 0)))
        stale = agg.flush()
        assert stale is not None and stale.ts == datetime(2026, 11, 10, 9, 0)
        assert not _is_session_last_bar("rb", stale.ts)
        assert not TickFinalState().should_emit(stale)


class TestTickFinalDrivesAggregation:
    def test_tick_final_finalizes_all_intervals(self) -> None:
        agg = MultiIntervalAggregator("rb")
        for minute in range(0, 29):
            agg.on_final(_minute_bar(datetime(2026, 11, 10, 11, minute), 3500 + minute))
        rows = agg.on_final(_minute_bar(datetime(2026, 11, 10, 11, 29), 3530))
        assert {(bar.interval_minutes, bar.ts) for bar in rows} == {
            (3, datetime(2026, 11, 10, 11, 27)),
            (5, datetime(2026, 11, 10, 11, 25)),
            (15, datetime(2026, 11, 10, 11, 15)),
            (30, datetime(2026, 11, 10, 11, 0)),
            (60, datetime(2026, 11, 10, 11, 0)),
        }
        # day 首根（11-09 21:00）与 4h 08:00 桶缺更早的 1m → 不产 final
        assert all(bar.interval_minutes not in (240, 1440) for bar in rows)
        assert all(bar.final is True for bar in rows)

    def test_tq_override_reaggregates_same_timestamp(self) -> None:
        agg = MultiIntervalAggregator("rb")
        for minute in range(0, 30):
            agg.on_final(_minute_bar(datetime(2026, 11, 10, 11, minute), 3500 + minute))
        corrected = _minute_bar(datetime(2026, 11, 10, 11, 29), 3600, volume=99)
        # 已 final 桶先收到迟到 1m（TQ 后到）：默认不重写
        assert agg.on_final(corrected) == []
        rows = agg.override_final(corrected)
        # 4h 08:00 桶缺更早的 1m 未 final，不在最近定稿窗口
        assert {bar.interval_minutes for bar in rows} == {3, 5, 15, 30, 60}
        five = next(bar for bar in rows if bar.interval_minutes == 5)
        assert Decimal(five.close) == Decimal("3600")
        # 11:25–11:28 各 10 手 + 覆盖后的 11:29 99 手
        assert Decimal(five.volume) == Decimal("139")
        # 已按 TQ 覆盖重算的 3m–60m 不再留迟到记录；4h 缺根未 final，
        # 水位已推进，因此 11:29 仍登记为 4h 迟到 1m（不重开桶）
        assert agg.pop_late_bars() == [("4h", datetime(2026, 11, 10, 11, 29))]
        # 同值覆盖幂等：不再产生新的 final
        assert agg.override_final(corrected) == []


class TestTickInsufficientCoverage:
    """2026-11-16 review：单 tick 不 final、覆盖不足只上报一次、TQ 到达即清。"""

    def test_single_seed_tick_is_not_a_flushable_final(self) -> None:
        """重启时唯一一条基准 quote 落在段末桶：保持 forming，覆盖判定为假。"""
        agg = BarAggregator("rb", 1)
        agg.on_tick(_tick(datetime(2026, 11, 10, 14, 59)), seed=True)
        bar = agg.flush()
        assert bar is not None and bar.ts == datetime(2026, 11, 10, 14, 59)
        assert _is_session_last_bar("rb", bar.ts)
        # 状态机认为它是段末候选，但 BarAggregator 覆盖不足 → 调用方不得发 final
        assert TickFinalState().should_emit(bar)
        assert not agg.tick_coverage().is_valid()

    def test_two_ticks_at_session_end_allow_flush(self) -> None:
        agg = BarAggregator("rb", 1)
        agg.on_tick(_tick(datetime(2026, 11, 10, 14, 59, 0), "3500", volume=1000))
        agg.on_tick(_tick(datetime(2026, 11, 10, 14, 59, 30), "3502", volume=1004))
        bar = agg.flush()
        assert bar is not None and bar.ts == datetime(2026, 11, 10, 14, 59)
        assert agg.tick_coverage().is_valid()
        assert Decimal(str(bar.volume)) == Decimal("4")

    def test_insufficient_gap_reported_once_and_cleared_by_tq(self) -> None:
        state = TickFinalState()
        last = _minute_bar(datetime(2026, 11, 10, 14, 59))
        assert state.should_report_insufficient(last)
        state.mark_insufficient(last)
        # 同一桶每次循环不再重复刷 data_gap
        assert not state.should_report_insufficient(last)
        # TQ final 到达同 ts：取走标记（调用方清 Redis + 发布 cleared）
        assert state.take_insufficient("rb", last.ts)
        assert not state.take_insufficient("rb", last.ts)

    @pytest.mark.parametrize(
        ("marker", "should_report"),
        [
            ("mark_no_trade", "should_report_no_trade"),
            ("mark_missing_contract", "should_report_missing_contract"),
            ("mark_insufficient", "should_report_insufficient"),
        ],
    )
    def test_tq_final_clears_matching_tick_gap_and_data_gap(self, marker: str, should_report: str) -> None:
        """no_trade/missing_contract/insufficient：TQ final 同 ts 清 1m data_gap。"""
        state = TickFinalState()
        last = _minute_bar(datetime(2026, 11, 10, 14, 59))
        getattr(state, marker)(last)
        cleared: list[tuple[str, str, str]] = []

        def clear(symbol: str, interval: str, *, reason: str) -> None:
            cleared.append((symbol, interval, reason))

        assert _clear_tick_gap_on_tq_final(state, "rb", last.ts, clear) is True
        assert cleared == [("rb", "1m", "tq_final_arrived")]
        assert getattr(state, should_report)(last) is True
        # 同 ts 重复到达不再重复清 data_gap
        assert _clear_tick_gap_on_tq_final(state, "rb", last.ts, clear) is False
        assert cleared == [("rb", "1m", "tq_final_arrived")]

    def test_different_ts_or_symbol_does_not_clear_tick_gap(self) -> None:
        state = TickFinalState()
        last = _minute_bar(datetime(2026, 11, 10, 14, 59))
        state.mark_no_trade(last)
        cleared: list[tuple[str, str, str]] = []

        def clear(symbol: str, interval: str, *, reason: str) -> None:
            cleared.append((symbol, interval, reason))

        assert _clear_tick_gap_on_tq_final(state, "rb", datetime(2026, 11, 10, 14, 58), clear) is False
        assert _clear_tick_gap_on_tq_final(state, "hc", last.ts, clear) is False
        assert cleared == []
        assert not state.should_report_no_trade(last)
        assert _clear_tick_gap_on_tq_final(state, "rb", last.ts, clear) is True

    def test_take_gap_marker_keeps_unrelated_ts_marker(self) -> None:
        state = TickFinalState()
        first = _minute_bar(datetime(2026, 11, 10, 14, 59))
        other = _minute_bar(datetime(2026, 11, 10, 14, 58))
        state.mark_insufficient(first)
        state.mark_missing_contract(other)
        assert state.take_gap_marker("rb", first.ts) is True
        # 匹配 ts 的标记已清除，无关 ts 的标记仍保留
        assert state.should_report_insufficient(first) is True
        assert state.should_report_missing_contract(other) is False
        assert state.take_gap_marker("rb", other.ts) is True
        assert state.should_report_missing_contract(other) is True

    def test_tick_final_payload_is_provisional_and_tq_is_not(self) -> None:
        tick_bar = replace(_minute_bar(datetime(2026, 11, 10, 14, 59)), final=True, provisional=True)
        payload = _payload_from_bar(tick_bar, "rb2701")
        assert payload["final"] is True
        assert payload["provisional"] is True
        assert payload["source"] == "tick"

        tq_payload = _bar_payload(_row_at("2026-11-10 14:59", 3500.0), "rb", 1, "rb2701", final=True)
        assert tq_payload["provisional"] is False
        assert tq_payload["source"] == "tq"


class TestProvisionalNotPersisted:
    """2026-11-16：provisional 只发 Redis 展示，Parquet 只写 TQ final。

    tick 兜底末根没有 TQ 定稿值；写盘会让重启后的策略恢复/回测/启动水位
    按暂定 OHLCV 决策。缺失的 TQ final 由 backfill/maintenance 补齐。
    """

    def test_provisional_1m_not_queued(self) -> None:
        pending: dict[tuple[str, str, str], list[Bar]] = {}
        provisional = replace(_minute_bar(datetime(2026, 11, 10, 14, 59)), provisional=True)
        assert _queue_persist_bars(pending, "rb", "1m", [provisional]) == 0
        assert pending == {}

    def test_provisional_only_data_not_written_and_not_read_after_restart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """provisional 不入 pending → 无 Parquet 文件 → 重启 load_bars/水位为空。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        pending: dict[tuple[str, str, str], list[Bar]] = {}
        provisional = replace(_minute_bar(datetime(2026, 11, 10, 14, 59)), provisional=True)
        _queue_persist_bars(pending, "rb", "1m", [provisional])
        for (symbol, interval, _source), bars in pending.items():
            parquet_store.append_bars(bars, symbol, interval)

        assert not (tmp_path / "bars" / "1m" / "rb.parquet").exists()
        assert parquet_store.load_bars("rb", "1m") is None
        assert _load_watermarks({("rb", "1m"): object()}) == {}

    def test_tq_final_1m_is_persisted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        pending: dict[tuple[str, str, str], list[Bar]] = {}
        final = _minute_bar(datetime(2026, 11, 10, 14, 59), 3500)
        assert _queue_persist_bars(pending, "rb", "1m", [final]) == 1
        for (symbol, interval, _source), bars in pending.items():
            parquet_store.append_bars(bars, symbol, interval)

        loaded = parquet_store.load_bars("rb", "1m")
        assert loaded is not None and [bar.ts for bar in loaded] == [final.ts]
        assert all(bar.provisional is False for bar in loaded)
        # 重启水位来自 TQ final，而不是 tick provisional
        assert _load_watermarks({("rb", "1m"): object()}) != {}

    def test_big_intervals_persisted_only_after_tq_final(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """全部大周期由 tick provisional 驱动时只展示；TQ final 覆盖后才落盘。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        aggregator = MultiIntervalAggregator("rb")
        pending: dict[tuple[str, str, str], list[Bar]] = {}

        # 11:00–11:28 已由 TQ 定稿；仅段末 11:29 是 tick 兜底的 provisional
        for minute in range(0, 29):
            aggregator.on_final(_minute_bar(datetime(2026, 11, 10, 11, minute), 3500 + minute))
        provisional_last = replace(_minute_bar(datetime(2026, 11, 10, 11, 29), 3529), provisional=True)
        for bar in aggregator.on_final(provisional_last):
            assert bar.provisional is True
            _queue_persist_bars(pending, "rb", interval_name(bar.interval_minutes), [bar])
        assert pending == {}
        assert not (tmp_path / "bars").exists()

        # TQ final 后到同 ts：override 重算为正式 final → 才进入落盘队列
        tq_last = _minute_bar(datetime(2026, 11, 10, 11, 29), 3600)
        assert aggregator.on_final(tq_last) == []
        corrected = aggregator.override_final(tq_last)
        assert {bar.interval_minutes for bar in corrected} == {3, 5, 15, 30, 60}
        assert all(bar.provisional is False for bar in corrected)
        for bar in corrected:
            _queue_persist_bars(pending, "rb", interval_name(bar.interval_minutes), [bar])
        for (symbol, interval, _source), bars in pending.items():
            parquet_store.append_bars(bars, symbol, interval)

        for interval in ("3m", "5m", "15m", "30m", "60m"):
            loaded = parquet_store.load_bars("rb", interval)
            assert loaded is not None and loaded
            assert all(bar.provisional is False for bar in loaded)
        # 4h 08:00 桶缺更早的 1m → 未 final，因此没有落盘
        assert parquet_store.load_bars("rb", "4h") is None
