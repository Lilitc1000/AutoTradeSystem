"""tq_stream 秒级 1m forming（ATS_TICK_FORMING）与 final 落盘纪律测试。

覆盖：
- quote → Tick 转换（时间/价格字段缺失 fail-closed）；
- tick 聚合 1s forming（每轮每品种最多一条、内容不变不重发、final 水位守卫）；
- 1m final 仍以 TQ kline 为准（emit_forming=False 时不出 forming）；
- 批量 append_bars 幂等（G-03）；
- 启动水位从 Parquet 恢复并补 pause/重启缺口（时区逆变换）；
- 86 品种合成压测与离线 replay（不依赖开盘/网络）。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from futures_trading.common.types import Price, Quantity
from futures_trading.processes.tq_stream import (
    _bar_from_row,
    _bar_payload,
    _collect_forming_bars,
    _collect_persist_rows,
    _load_watermarks,
    _payload_from_bar,
    _quote_tick,
    _to_beijing,
    _watermark_from_parquet,
)
from futures_trading.trading.application.dtos import Tick
from futures_trading.trading.infrastructure import parquet_store
from futures_trading.trading.infrastructure.bar_aggregator import BarAggregator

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


def _tick(ts: datetime, price: str = "3500", volume: int = 1000, oi: int = 500) -> Tick:
    return Tick(
        symbol="rb",
        ts=ts,
        last_price=Price(Decimal(price)),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal(oi)),
    )


def _kl_ns(pairs: list[tuple[str, float]]) -> pd.DataFrame:
    """按北京时间构造 tqsdk 真实格式的 kline（datetime=UTC 纳秒纪元）。"""
    return pd.DataFrame(
        {
            "datetime": [
                pd.Timestamp(ts, tz="Asia/Shanghai").tz_convert("UTC").value for ts, _ in pairs
            ],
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
        assert [(int(r["datetime"]), final) for r, final in rows] == [
            (int(kl["datetime"].iloc[0]), True)
        ]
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
        assert [int(r["datetime"]) for r, final in rows if final] == [
            int(kl2["datetime"].iloc[1])
        ]
        assert float(rows[0][0]["close"]) == 3505.0


class TestBatchAppendIdempotent:
    def test_batch_append_once_and_repeat_is_idempotent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    def test_final_overwrites_same_ts_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    def test_latest_ts_reads_last_row_group(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """大文件只读最后一个 row group：水位必须来自最新一根。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        bars = [
            _bar_from_row(_row_at(f"2026-11-10 09:0{m}", 3500.0 + m), "rb", 1, "rb2701")
            for m in range(3)
        ]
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
        old = [
            _bar_from_row(_row_at(f"2026-11-10 09:0{m}", 3500.0 + m), "rb", 1, "rb2701")
            for m in range(3)
        ]
        old[-1] = _bar_from_row(_row_at("2026-11-10 09:02", 9999.0), "rb", 1, "rb2701")
        parquet_store.append_bars(old, "rb", "1m")

        klines = {("rb", "1m"): object()}
        watermarks = _load_watermarks(klines)
        assert list(watermarks) == [("rb", "1m")]
        # 水位故意回退一个周期（09:01），让 09:02 被 TQ 定稿值覆盖
        assert watermarks[("rb", "1m")] == _watermark_from_parquet(datetime(2026, 11, 10, 9, 1))

        # 重启后 TQ 序列已推进到 09:05（完成）+ 09:06（forming）
        kl = _kl_ns(
            [(f"2026-11-10 09:0{m}", 3500.0 + m) for m in range(7)]
        )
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
        new_bars = [
            _bar_from_row(row, "rb", 1, "rb2701") for row, final in rows if final
        ]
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
        assert [int(r["datetime"]) for r, _ in rows] == [
            int(resumed["datetime"].iloc[m]) for m in range(1, 5)
        ]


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
            aggs[symbol].on_tick(
                _tick(T0, str(3000 + index), volume=1000 + index, oi=500 + index)
            )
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
