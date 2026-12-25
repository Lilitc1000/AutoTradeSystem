"""tq_stream 落盘与去重逻辑单测（F-88 / F-89 / F-71）。"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.processes import tq_derived, tq_stream
from futures_trading.processes.derived_repair import DERIVED_DIRTY_TTL_SECONDS
from futures_trading.processes.tick_final import LateBarLogReporter
from futures_trading.processes.tq_bar_format import (
    _bar_from_row,
    _bar_payload,
    _payload_from_bar,
    _to_beijing,
    _tq_source_channels,
)
from futures_trading.processes.tq_derived import (
    _gap_dirty_marks,
    _merge_derived_dirty_entries,
    _record_derived_dirty,
    _record_late_bars,
    _report_seed_observations,
)
from futures_trading.processes.tq_persist import (
    _collect_persist_rows,
    _is_new_bar,
    _queue_persist_bars,
)
from futures_trading.processes.tq_quote import _quote_payload
from futures_trading.processes.tq_stream import (
    _concretize_seed_contracts,
    _configured_main_contract,
    _contracts_from_symbol_info,
    _refresh_main_contracts,
    _resolve_contract,
    _tq_symbol,
)
from futures_trading.processes.tq_watermark import (
    _local_day_seed_bars,
    _merge_seed_bars,
    _seed_bucket_sources,
    _seed_writable_bars,
)
from futures_trading.trading.infrastructure.market_data.bar_aggregation import interval_name

from ._derived_dirty_redis import FakeDirtyRedis as _FakeRedis


def _row(close_oi: object = 12345.0) -> pd.Series:
    """构造一根 TQSDK kline row（datetime 为 UTC 纳秒纪元）。"""
    return pd.Series(
        {
            "datetime": pd.Timestamp("2026-10-22 09:00:00", tz="UTC").value,
            "open": 3500.0,
            "high": 3510.0,
            "low": 3490.0,
            "close": 3505.0,
            "volume": 100.0,
            "close_oi": close_oi,
        }
    )


class TestPersistBarOpenInterest:
    """F-88：落盘 Bar 的 OI 必须来自 close_oi，不能恒为 0。"""

    def test_open_interest_comes_from_close_oi(self) -> None:
        bar = _bar_from_row(_row(), "rb", 1, "rb2701")
        # Bar 的 Price/Quantity 是 NewType（运行时为传入的字符串），按 Decimal 校验数值
        assert Decimal(str(bar.open_interest)) == Decimal("12345")
        assert Decimal(str(bar.open_interest)) > 0

    def test_missing_or_nan_close_oi_falls_back_to_zero(self) -> None:
        nan_bar = _bar_from_row(_row(float("nan")), "rb", 1, "rb2701")
        none_bar = _bar_from_row(_row(None), "rb", 1, "rb2701")
        assert Decimal(str(nan_bar.open_interest)) == Decimal("0")
        assert Decimal(str(none_bar.open_interest)) == Decimal("0")

    def test_persisted_parquet_has_positive_open_interest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """写入路径抽查：落盘后的 Parquet 行 OI > 0（运行态抽查留给 test）。"""
        from futures_trading.trading.infrastructure.market_data import parquet_store

        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        bar = _bar_from_row(_row(), "rb", 1, "rb2701")
        parquet_store.append_bars([bar], "rb", "1m")

        df = pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet")
        assert float(df.iloc[-1]["open_interest"]) > 0
        assert float(df.iloc[-1]["open_interest"]) == 12345.0


def _row_at(ts: str, close: float, close_oi: float = 12345.0) -> pd.Series:
    """按指定 ts 构造 kline row（datetime 为 UTC 纳秒纪元）。"""
    return pd.Series(
        {
            "datetime": pd.Timestamp(ts, tz="UTC").value,
            "open": close - 5,
            "high": close + 5,
            "low": close - 10,
            "close": close,
            "volume": 100.0,
            "close_oi": close_oi,
        }
    )


def _kl(pairs: list[tuple[str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "datetime": pd.to_datetime([p[0] for p in pairs]),
            "close": [p[1] for p in pairs],
        }
    )


def _kl_beijing(pairs: list[tuple[str, float]]) -> pd.DataFrame:
    """按北京时间构造 TQ 纳秒纪元 kline（datetime 为 UTC epoch ns）。"""
    return pd.DataFrame(
        {
            "datetime": [pd.Timestamp(ts, tz="Asia/Shanghai").tz_convert("UTC").value for ts, _ in pairs],
            "close": [close for _, close in pairs],
        }
    )


def _hhmm(row: Any) -> str:
    return _to_beijing(row["datetime"]).strftime("%H:%M")


class TestFormingAndClosedBarDedup:
    """F-89：forming bar 写入后，下一根完成 bar 不得被去重跳过。"""

    def test_closed_bar_is_not_skipped_after_forming_bar(self) -> None:
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")

        # 1) 09:00（完成）+ 09:01（forming）：首轮落完成 09:00 + forming 09:01
        kl = _kl([("2026-10-22 09:00", 3500.0), ("2026-10-22 09:01", 3501.0)])
        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
        )
        assert [(str(r["datetime"]), final) for r, final in rows] == [
            ("2026-10-22 09:00:00", True),
            ("2026-10-22 09:01:00", False),
        ]

        # 2) 09:02 出现 → 09:01 完成（close 定稿为 3505）；必须再次落盘
        kl = _kl(
            [
                ("2026-10-22 09:00", 3500.0),
                ("2026-10-22 09:01", 3505.0),
                ("2026-10-22 09:02", 3506.0),
            ]
        )
        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
        )
        written = {str(r["datetime"]): r["close"] for r, _final in rows}
        assert "2026-10-22 09:01:00" in written
        assert written["2026-10-22 09:01:00"] == 3505.0
        assert written["2026-10-22 09:02:00"] == 3506.0

    def test_repeated_force_does_not_rewrite_same_bar(self) -> None:
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")
        kl = _kl([("2026-10-22 09:00", 3500.0), ("2026-10-22 09:01", 3501.0)])

        assert (
            len(
                _collect_persist_rows(
                    kl,
                    force=True,
                    last_closed_ts=last_closed,
                    last_forming_ts=last_forming,
                    key=key,
                )
            )
            == 2
        )
        assert (
            _collect_persist_rows(
                kl,
                force=True,
                last_closed_ts=last_closed,
                last_forming_ts=last_forming,
                key=key,
            )
            == []
        )

    def test_pause_resume_backfills_all_missed_closed_bars(self) -> None:
        """pause 跨过多个 bar 周期：恢复后按水位补写全部完成 bar，无 ts 缺口。"""
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")
        last_closed[key] = str(pd.Timestamp("2026-10-22 09:02"))

        # resume 后序列已推进到 09:05（完成）+ 09:06（forming）
        kl = _kl(
            [
                ("2026-10-22 09:00", 3500.0),
                ("2026-10-22 09:01", 3501.0),
                ("2026-10-22 09:02", 3502.0),
                ("2026-10-22 09:03", 3503.0),
                ("2026-10-22 09:04", 3504.0),
                ("2026-10-22 09:05", 3505.0),
                ("2026-10-22 09:06", 3506.0),
            ]
        )
        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
        )
        assert [str(r["datetime"]) for r, _final in rows] == [
            "2026-10-22 09:03:00",
            "2026-10-22 09:04:00",
            "2026-10-22 09:05:00",
            "2026-10-22 09:06:00",
        ]
        assert last_closed[key] == "2026-10-22 09:05:00"

        # 下一轮无新完成 bar，不得重复写
        assert (
            _collect_persist_rows(
                kl,
                force=False,
                last_closed_ts=last_closed,
                last_forming_ts=last_forming,
                key=key,
            )
            == []
        )

    def test_pause_resume_backfill_with_epoch_ns_datetime(self) -> None:
        """tqsdk 真实格式（纳秒纪元 int）下补写同样按水位工作。"""
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")

        def ns(ts: str) -> int:
            return int(pd.Timestamp(ts, tz="UTC").value)

        last_closed[key] = str(ns("2026-10-22 09:02"))
        kl = pd.DataFrame(
            {
                "datetime": [ns(f"2026-10-22 09:0{m}") for m in range(7)],
                "close": [3500.0 + m for m in range(7)],
            }
        )
        rows = _collect_persist_rows(
            kl,
            force=False,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
        )
        assert [r["close"] for r, _final in rows] == [3503.0, 3504.0, 3505.0]
        assert last_closed[key] == str(ns("2026-10-22 09:05"))

    def test_closed_bar_overwrites_forming_bar_in_parquet(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """forming 先落盘、完成 bar 后落盘：同 ts 只留最终 OHLCV。"""
        from futures_trading.trading.infrastructure.market_data import parquet_store

        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        forming = _bar_from_row(_row_at("2026-10-22 09:01:00", 3501.0), "rb", 1, "rb2701")
        closed = _bar_from_row(_row_at("2026-10-22 09:01:00", 3505.0), "rb", 1, "rb2701")
        parquet_store.append_bars([forming], "rb", "1m")
        parquet_store.append_bars([closed], "rb", "1m")

        df = pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet")
        assert len(df) == 1
        assert float(df.iloc[0]["close"]) == 3505.0

    def test_closed_and_forming_use_independent_keys(self) -> None:
        seen: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")
        assert _is_new_bar(seen, key, "t1") is True
        assert _is_new_bar(seen, key, "t1") is False
        assert _is_new_bar(seen, key, "t2") is True


class TestFinalSemantics:
    """F-82 A1-2：完成 bar=final、forming=false、收盘末根有 final 兜底。"""

    def test_bar_payload_carries_explicit_final(self) -> None:
        row = _row_at("2026-10-22 09:00:00", 3500.0)
        assert _bar_payload(row, "rb", 1, "rb2701", final=False)["final"] is False
        assert _bar_payload(row, "rb", 1, "rb2701", final=True)["final"] is True

    def test_closed_bar_is_final_and_forming_is_not(self) -> None:
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        last_final: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")
        kl = _kl([("2026-10-22 09:00", 3500.0), ("2026-10-22 09:01", 3501.0)])
        # bar 尚未到结束时刻 → 最后一根只能是 forming。
        now = _to_beijing(kl["datetime"].iloc[-1]).to_pydatetime() + timedelta(seconds=30)

        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            now=now,
            minutes=1,
        )

        assert [(str(r["datetime"]), final) for r, final in rows] == [
            ("2026-10-22 09:00:00", True),
            ("2026-10-22 09:01:00", False),
        ]

    def test_session_last_bar_gets_final_after_session_end(self) -> None:
        """收盘末根等不来下一根：session 段结束后 force 周期补发 final。"""
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        last_final: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")
        kl = _kl_beijing([("2026-11-10 11:28", 3500.0), ("2026-11-10 11:29", 3501.0)])
        now = datetime(2026, 11, 10, 11, 30, 1)

        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            now=now,
            minutes=1,
            emit_forming=False,
        )

        assert [(_hhmm(r), final) for r, final in rows] == [
            ("11:28", True),
            ("11:29", True),
        ]
        # 同一根不得每个 30s 周期重复发 final。
        assert (
            _collect_persist_rows(
                kl,
                force=True,
                last_closed_ts=last_closed,
                last_forming_ts=last_forming,
                key=key,
                last_final_ts=last_final,
                now=now,
                minutes=1,
                emit_forming=False,
            )
            == []
        )

    def test_mid_session_last_bar_waits_for_next_bar(self) -> None:
        """段内最后一根（如 11:28）不能因“时间已过”被误标 final。"""
        key = ("rb", "1m")
        kl = _kl_beijing([("2026-11-10 11:27", 3500.0), ("2026-11-10 11:28", 3501.0)])
        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts={key: str(kl["datetime"].iloc[0])},
            last_forming_ts={},
            key=key,
            last_final_ts={},
            now=datetime(2026, 11, 10, 11, 29, 30),
            minutes=1,
            emit_forming=False,
        )
        assert rows == []

    @pytest.mark.parametrize(
        ("symbol", "last_ts", "now"),
        [
            ("rb", "2026-11-10 11:29", datetime(2026, 11, 10, 11, 30, 1)),
            ("rb", "2026-11-10 14:59", datetime(2026, 11, 10, 15, 0, 1)),
            ("T", "2026-11-10 15:14", datetime(2026, 11, 10, 15, 15, 1)),
            ("rb", "2026-11-10 22:59", datetime(2026, 11, 10, 23, 0, 1)),
            ("cu", "2026-11-11 00:59", datetime(2026, 11, 11, 1, 0, 1)),
            ("ag", "2026-11-11 02:29", datetime(2026, 11, 11, 2, 30, 1)),
        ],
    )
    def test_tq_last_bar_final_at_each_session_close(self, symbol: str, last_ts: str, now: datetime) -> None:
        """日盘/午休/夜盘三档/国债收盘：段末最后一根补发 final。"""
        key = (symbol, "1m")
        last_dt = datetime.fromisoformat(last_ts)
        prev_ts = (last_dt - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M")
        kl = _kl_beijing([(prev_ts, 3500.0), (last_ts, 3501.0)])
        rows = _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts={key: str(kl["datetime"].iloc[0])},
            last_forming_ts={},
            key=key,
            last_final_ts={},
            now=now,
            minutes=1,
            emit_forming=False,
        )
        assert [(_hhmm(r), final) for r, final in rows] == [(last_dt.strftime("%H:%M"), True)]

    def test_next_closed_bar_still_emitted_after_final_fallback(self) -> None:
        """兜底 final 后 tqsdk 推来下一根：上一根走完成 bar 路径再次 final（内容相同）。"""
        last_closed: dict[tuple[str, str], str] = {}
        last_forming: dict[tuple[str, str], str] = {}
        last_final: dict[tuple[str, str], str] = {}
        key = ("rb", "1m")
        kl = _kl_beijing([("2026-11-10 11:28", 3500.0), ("2026-11-10 11:29", 3501.0)])
        now = datetime(2026, 11, 10, 11, 30, 1)
        _collect_persist_rows(
            kl,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            now=now,
            minutes=1,
            emit_forming=False,
        )

        # 午后首根 13:30 出现：11:29 已由兜底 final，完成 bar 路径仍按水位补写
        kl2 = _kl_beijing(
            [
                ("2026-11-10 11:28", 3500.0),
                ("2026-11-10 11:29", 3501.0),
                ("2026-11-10 13:30", 3502.0),
            ]
        )
        rows = _collect_persist_rows(
            kl2,
            force=True,
            last_closed_ts=last_closed,
            last_forming_ts=last_forming,
            key=key,
            last_final_ts=last_final,
            now=datetime(2026, 11, 10, 13, 31, 1),
            minutes=1,
            emit_forming=False,
        )
        assert [(str(r["datetime"]), final) for r, final in rows] == [(str(kl2["datetime"].iloc[1]), True)]


def _quote(**overrides: Any) -> SimpleNamespace:
    """TQSDK Quote 替身：字段名照抄 tqsdk 3.10.3 `objs.Quote`（F-71）。"""
    fields: dict[str, Any] = {
        "datetime": "2026-11-10 01:32:42.000000",
        "last_price": 12677.0,
        "highest": 12750.0,
        "lowest": 12619.0,
        "open": 12700.0,
        "average": 12688.5,
        "volume": 282311,
        "amount": 3.5e11,
        "open_interest": 200000,
        "pre_close": 12650.0,
        "pre_settlement": 12610.0,
        "underlying_symbol": "SHFE.ag2701",
        "bid_price1": 12676.0,
        "bid_volume1": 3,
        "ask_price1": 12678.0,
        "ask_volume1": 5,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


class TestQuotePayloadFieldMapping:
    """F-71：快照 high/low/avg 必须来自 TQSDK highest/lowest/average。"""

    def test_maps_highest_lowest_average_to_payload_high_low_avg(self) -> None:
        payload = _quote_payload(_quote(), "ag")
        assert payload["high"] == "12750.0"
        assert payload["low"] == "12619.0"
        assert payload["avg"] == "12688.5"
        # 对外键名保持 CTP 契约；TQSDK 原字段名不泄露给消费侧
        for raw_key in ("highest", "lowest", "average"):
            assert raw_key not in payload

    def test_missing_fields_stay_null_without_faking(self) -> None:
        """字段缺失/NaN 时保持 None，不用 open/last 等推导伪造高低。"""
        payload = _quote_payload(_quote(highest=float("nan"), lowest=None, average=float("nan")), "ag")
        assert payload["high"] is None
        assert payload["low"] is None
        assert payload["avg"] is None

    def test_other_quote_fields_remain_unchanged(self) -> None:
        """回归锚点：只改 high/low/avg 映射，其余 tick 契约字段不动。"""
        payload = _quote_payload(_quote(), "ag")
        assert payload["symbol"] == "ag"
        assert payload["last"] == "12677.0"
        assert payload["open"] == "12700.0"
        assert payload["pre_settlement"] == "12610.0"
        assert payload["pre_close"] == "12650.0"
        assert payload["volume"] == "282311"
        assert payload["contract"] == "SHFE.ag2701"
        assert payload["bids"] == [["12676.0", "3"]]
        assert payload["asks"] == [["12678.0", "5"]]

    def test_contract_override_replaces_stale_underlying_symbol(self) -> None:
        payload = _quote_payload(_quote(underlying_symbol="INE.ec2701"), "ec", contract="ec2703")
        assert payload["contract"] == "ec2703"
        assert payload["symbol"] == "ec"

    def test_tqsdk_quote_class_still_exposes_mapped_fields(self) -> None:
        """TQSDK 升级若改名，此锚点立即失败（F-71 根因防回归）。"""
        objs = pytest.importorskip("tqsdk.objs")
        quote = objs.Quote(None)
        for field in ("highest", "lowest", "average", "pre_settlement", "pre_close"):
            assert hasattr(quote, field), field
        for obsolete in ("high", "low", "avg_price", "prev_close"):
            assert not hasattr(quote, obsolete), obsolete


class TestCtpQuotePayloadCompatibility:
    """旧 CTP 快照路径字段名不变（tq_stream 与 md_gateway 双写同一 md:last）。"""

    def test_ctp_tick_payload_has_high_low_avg(self) -> None:
        from futures_trading.trading.infrastructure.ctp import mapping

        tick = mapping.ctp_depth_to_tick(
            {
                "LastPrice": "3505",
                "Volume": "100",
                "OpenInterest": "999",
                "HighestPrice": "3510",
                "LowestPrice": "3490",
                "AveragePrice": "3502.5",
                "UpdateTime": "09:35:00",
                "UpdateMillisec": 500,
            },
            symbol="rb",
        )
        payload = mapping.tick_to_payload(tick)
        assert payload["high"] == "3510"
        assert payload["low"] == "3490"
        assert payload["avg"] == "3502.5"


class TestAllPeriodPayloads:
    """全部页面周期：payload interval_minutes 与落盘周期名必须与 Bar 一致。"""

    @staticmethod
    def _bar(minutes: int, ts: datetime, *, provisional: bool = False) -> Bar:
        return Bar(
            symbol="rb",
            interval_minutes=minutes,
            ts=ts,
            open=Price(Decimal("3500")),
            high=Price(Decimal("3510")),
            low=Price(Decimal("3490")),
            close=Price(Decimal("3505")),
            volume=Quantity(Decimal("100")),
            open_interest=Quantity(Decimal("1000")),
            contract="rb2701",
            final=True,
            provisional=provisional,
        )

    @pytest.mark.parametrize(
        ("minutes", "name"),
        [
            (3, "3m"),
            (5, "5m"),
            (15, "15m"),
            (30, "30m"),
            (60, "60m"),
            (240, "4h"),
            (1440, "day"),
        ],
    )
    def test_payload_interval_minutes_and_parquet_name(self, minutes: int, name: str) -> None:
        payload = _payload_from_bar(self._bar(minutes, datetime(2026, 11, 10)), "rb2701")
        assert payload["interval_minutes"] == minutes
        assert payload["final"] is True
        assert interval_name(minutes) == name

    def test_day_payload_ts_is_trading_day_midnight(self) -> None:
        payload = _payload_from_bar(self._bar(1440, datetime(2026, 11, 10)), "rb2701")
        assert payload["ts"] == "2026-11-10T00:00:00"

    def test_day_provisional_final_not_queued(self) -> None:
        pending: dict[tuple[str, str, str], list[Bar]] = {}
        provisional = self._bar(1440, datetime(2026, 11, 10), provisional=True)
        assert _queue_persist_bars(pending, "rb", interval_name(1440), [provisional], source="tq") == 0
        assert pending == {}
        final = self._bar(1440, datetime(2026, 11, 10))
        assert _queue_persist_bars(pending, "rb", interval_name(1440), [final], source="tq") == 1
        assert [bar.ts for bar in pending[("rb", "day", "tq")]] == [datetime(2026, 11, 10)]

    def test_day_partial_forming_payload_and_not_queued(self) -> None:
        """缺首根的 day partial forming：payload 显式 partial=true，且不落盘。"""
        partial = replace(self._bar(1440, datetime(2026, 11, 10)), final=False, partial=True)
        payload = _payload_from_bar(partial, "rb2701")
        assert payload["final"] is False
        assert payload["partial"] is True
        assert payload["provisional"] is False
        pending: dict[tuple[str, str, str], list[Bar]] = {}
        assert _queue_persist_bars(pending, "rb", interval_name(1440), [partial]) == 0
        assert pending == {}
        # 完整 day final：partial=False，可入队落盘
        final = self._bar(1440, datetime(2026, 11, 10))
        assert _payload_from_bar(final, "rb2701")["partial"] is False
        assert _queue_persist_bars(pending, "rb", interval_name(1440), [final]) == 1


class TestContractFallback:
    """quote 订阅失败时写具体主力合约或空串，不得写品种码（KQ.m@rb → rb）。"""

    @staticmethod
    def _isolate_config(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
        monkeypatch.setattr(tq_stream, "_MAIN_CONTRACT_PATH", path)
        monkeypatch.setattr(tq_stream, "_MAIN_CONTRACTS", {})
        monkeypatch.setattr(tq_stream, "_MAIN_CONTRACTS_MTIME", None)

    def test_quote_underlying_symbol_is_normalized(self) -> None:
        quote = SimpleNamespace(underlying_symbol="SHFE.rb2701")
        assert _resolve_contract("rb", quote) == "rb2701"

    def test_missing_quote_falls_back_to_config_main_contract(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = tmp_path / "main_contracts.json"
        config.write_text('{"contracts": {"rb": "rb2701"}}', encoding="utf-8")
        self._isolate_config(monkeypatch, config)
        assert _configured_main_contract("rb") == "rb2701"
        assert _resolve_contract("rb", None) == "rb2701"

    def test_missing_quote_without_config_returns_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._isolate_config(monkeypatch, tmp_path / "missing.json")
        assert _resolve_contract("rb", None) == ""

    def test_missing_quote_with_9999_placeholder_returns_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = tmp_path / "main_contracts.json"
        config.write_text('{"contracts": {"rb": "rb9999"}}', encoding="utf-8")
        self._isolate_config(monkeypatch, config)
        assert _resolve_contract("rb", None) == ""


class TestMainContractRefresh:
    """长连接 KQ.m quote.underlying 滞后的主连刷新（2026-12-25 ec 故障回归）。"""

    def test_refreshes_stale_contract_from_symbol_info(self) -> None:
        rows = pd.DataFrame(
            [
                {"instrument_id": "KQ.m@INE.ec", "underlying_symbol": "INE.ec2703"},
                {"instrument_id": "KQ.m@SHFE.rb", "underlying_symbol": "SHFE.rb2705"},
            ]
        )
        cache = {"ec": "ec2701", "rb": "rb2705"}
        api = SimpleNamespace(query_symbol_info=lambda _symbols: rows)
        _refresh_main_contracts(api, ["ec", "rb"], cache)
        assert cache == {"ec": "ec2703", "rb": "rb2705"}

    def test_query_failure_keeps_existing_contract_cache(self) -> None:
        def _rtq_raise(_symbols: list[str]) -> pd.DataFrame:
            raise RuntimeError("tq timeout")

        api = SimpleNamespace(query_symbol_info=_rtq_raise)
        cache = {"ec": "ec2701"}
        _refresh_main_contracts(api, ["ec"], cache)
        assert cache["ec"] == "ec2701"

    def test_contracts_from_symbol_info_ignores_malformed_rows(self) -> None:
        rows = pd.DataFrame(
            [
                {"instrument_id": "KQ.m@INE.ec", "underlying_symbol": "INE.ec2703"},
                {"instrument_id": "INE.ec2701", "underlying_symbol": "INE.ec2701"},
                {"instrument_id": "KQ.m@INE.ec", "underlying_symbol": None},
            ]
        )
        assert _contracts_from_symbol_info(rows) == {"ec": "ec2703"}


def _seed_bar(ts: str, close: float, *, interval_minutes: int = 1) -> Bar:
    """构造 1m seed Bar（TQ final 落盘口径）。"""
    value = Decimal(str(close))
    return Bar(
        symbol="rb",
        interval_minutes=interval_minutes,
        ts=datetime.fromisoformat(ts),
        open=Price(value),
        high=Price(value + Decimal("2")),
        low=Price(value - Decimal("2")),
        close=Price(value),
        volume=Quantity(Decimal("10")),
        open_interest=Quantity(Decimal("1000")),
        contract="rb2701",
        final=True,
    )


class TestLocalDaySeed:
    """2026-11-17：启动 day 聚合优先本地完整当日 1m（TQ 200 根会缺夜盘首根）。"""

    def test_local_day_seed_reads_full_window_only(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """窗口外的脏行不得混入；窗口首根（前夜盘 21:00）必须保留。"""
        from futures_trading.trading.infrastructure.market_data import parquet_store

        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [
                _seed_bar("2026-11-09T20:59:00", 3500),  # 窗口外（20:59 竞价前）
                _seed_bar("2026-11-09T21:00:00", 3600),  # day 窗口首根
                _seed_bar("2026-11-09T21:01:00", 3601),
                _seed_bar("2026-11-10T09:00:00", 3610),
                _seed_bar("2026-11-10T15:00:00", 3620),  # 窗口外（收盘后）
            ],
            "rb",
            "1m",
        )

        bars = _local_day_seed_bars("rb", now=datetime(2026, 11, 10, 10, 0))

        assert [bar.ts.isoformat() for bar, _source in bars] == [
            "2026-11-09T21:00:00",
            "2026-11-09T21:01:00",
            "2026-11-10T09:00:00",
        ]
        # 旧文件/无 source 的 1m 行按 legacy 读，供 seed 判定来源
        assert [source for _bar, source in bars] == ["legacy", "legacy", "legacy"]
        assert Decimal(str(bars[0][0].open)) == Decimal("3600")

    def test_local_day_seed_empty_without_parquet(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from futures_trading.trading.infrastructure.market_data import parquet_store

        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        assert _local_day_seed_bars("rb", now=datetime(2026, 11, 10, 10, 0)) == []

    def test_merge_keeps_local_first_bar_and_tq_tail(self) -> None:
        """本地完整窗口打底，TQ 200 根覆盖同 ts 并补尾部，首根不能被抹掉。"""
        local = [
            (_seed_bar("2026-11-09T21:00:00", 3600), "legacy"),
            (_seed_bar("2026-11-09T21:01:00", 3601), "legacy"),
        ]
        tq = [
            _seed_bar("2026-11-09T21:01:00", 3605),  # 同 ts：TQ 最新值生效
            _seed_bar("2026-11-10T09:00:00", 3610),  # 本地缺的尾部
        ]

        merged = _merge_seed_bars(local, tq)

        assert [bar.ts.isoformat() for bar, _source in merged] == [
            "2026-11-09T21:00:00",
            "2026-11-09T21:01:00",
            "2026-11-10T09:00:00",
        ]
        assert Decimal(str(merged[0][0].open)) == Decimal("3600")
        assert Decimal(str(merged[1][0].close)) == Decimal("3605")
        # 同 ts 被 TQ 覆盖后来源为 tq；本地独有首根保留原来源
        assert [source for _bar, source in merged] == ["legacy", "tq", "tq"]

    def test_seeded_day_forming_is_complete_with_correct_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """重启后 SSE day forming 与 REST 1m 聚合同口径：非 partial、open 正确。"""
        from futures_trading.trading.infrastructure.market_data import parquet_store

        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [
                _seed_bar("2026-11-09T21:00:00", 3600),
                _seed_bar("2026-11-09T21:01:00", 3610),
                _seed_bar("2026-11-10T09:00:00", 3620),
            ],
            "rb",
            "1m",
        )
        bars = _local_day_seed_bars("rb", now=datetime(2026, 11, 10, 10, 0))
        aggregator = tq_stream.MultiIntervalAggregator("rb", {"day": 1440})
        aggregator.seed([bar for bar, _source in bars])

        rows = [
            row
            for row in aggregator.on_forming(
                replace(
                    _seed_bar("2026-11-10T10:00:00", 3630, interval_minutes=1),
                    final=False,
                )
            )
            if row.interval_minutes == 1440
        ]
        assert len(rows) == 1
        day = rows[0]
        assert day.ts == datetime(2026, 11, 10, 0, 0)
        assert day.partial is False  # 首根已在桶内 → 不是 partial
        assert Decimal(str(day.open)) == Decimal("3600")  # 夜盘首根 open，非 09:00
        assert Decimal(str(day.high)) == Decimal("3632")
        assert Decimal(str(day.low)) == Decimal("3598")
        assert Decimal(str(day.volume)) == Decimal("40")  # 3 根 final + forming

    def test_local_day_seed_reads_source_column(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """本地 1m 的 source 随 seed 返回，供跨源判定；旧行按 legacy。"""
        from futures_trading.trading.infrastructure.market_data import parquet_store

        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars([_seed_bar("2026-11-09T21:00:00", 3600)], "rb", "1m", source="tq")
        parquet_store.append_bars([_seed_bar("2026-11-09T21:01:00", 3601)], "rb", "1m", source="ctp")
        parquet_store.append_bars([_seed_bar("2026-11-09T21:02:00", 3602)], "rb", "1m")

        bars = _local_day_seed_bars("rb", now=datetime(2026, 11, 10, 10, 0))

        assert [source for _bar, source in bars] == ["tq", "ctp", "legacy"]

    def test_seed_writable_bars_requires_pure_tq_source(self) -> None:
        """seed 派生桶只有全桶 1m 来源为 tq 才可写；CTP/legacy/跨源不写。"""
        bucket = _seed_bar("2026-11-10T09:00:00", 3500, interval_minutes=5)
        pure_tq = [(_seed_bar(f"2026-11-10T09:0{i}:00", 3500 + i), "tq") for i in range(5)]
        assert _seed_writable_bars([bucket], pure_tq) == [bucket]

        mixed = [(_seed_bar(f"2026-11-10T09:0{i}:00", 3500 + i), "ctp" if i == 2 else "tq") for i in range(5)]
        assert _seed_writable_bars([bucket], mixed) == []

        legacy = [(_seed_bar(f"2026-11-10T09:0{i}:00", 3500 + i), "legacy") for i in range(5)]
        assert _seed_writable_bars([bucket], legacy) == []

    def test_seed_bucket_sources_uses_trading_day_for_day_bucket(self) -> None:
        """day 桶来源判定按交易日归属：前夜盘 21:00 也计入当日桶。"""
        day_bar = _seed_bar("2026-11-10T00:00:00", 3500, interval_minutes=1440)
        entries = [
            (_seed_bar("2026-11-09T21:00:00", 3600), "tq"),
            (_seed_bar("2026-11-10T09:00:00", 3610), "tq"),
        ]
        assert _seed_bucket_sources(day_bar, entries) == {"tq"}


class TestSeedKeepsTqSourceLabel:
    """启动 seed 来自 TQ 主连序列：保留 ``KQ.m`` 标签，不按日期伪造具体合约。"""

    def test_seed_label_is_tq_series(self) -> None:
        assert _tq_symbol("rb") == "KQ.m@SHFE.rb"

    def test_seed_date_mapping_removed(self) -> None:
        assert not hasattr(tq_stream, "_map_seed_contracts")
        assert not hasattr(tq_stream, "_load_seed_contract_map")


class TestSeedCurrentDayContract:
    """B-027：启动 seed 当日桶使用刷新后的具体合约，历史桶保留 KQ.m 标签。"""

    def test_current_day_seed_uses_concrete_contract(self) -> None:
        today_bar = replace(_seed_bar("2026-12-25T14:50:00", 2368.5, interval_minutes=5), contract="KQ.m@INE.ec")
        old_bar = replace(_seed_bar("2026-12-24T14:50:00", 3769.5, interval_minutes=5), contract="KQ.m@INE.ec")
        out = _concretize_seed_contracts(
            [today_bar, old_bar], contract="ec2703", now=datetime(2026, 12, 25, 14, 55)
        )
        assert [bar.contract for bar in out] == ["ec2703", "KQ.m@INE.ec"]

    def test_empty_contract_keeps_seed_labels_unchanged(self) -> None:
        bar = replace(_seed_bar("2026-12-25T14:50:00", 2368.5, interval_minutes=5), contract="KQ.m@INE.ec")
        assert _concretize_seed_contracts([bar], contract="", now=datetime(2026, 12, 25, 14, 55)) == [bar]


class TestTqSourceChannel:
    """CTP-B：TQ 源频道 ``md.bar.tq.{symbol}`` 只承载 source=tq 的 bar。"""

    def test_tq_source_payload_goes_to_source_channel(self) -> None:
        payload = {
            "symbol": "rb",
            "interval_minutes": 1,
            "ts": "2026-11-10T09:01:00",
            "final": True,
            "provisional": False,
            "partial": False,
            "source": "tq",
        }
        channels = _tq_source_channels("rb", payload)
        assert channels == [("md.bar.tq.rb", payload)]

    def test_tick_provisional_is_not_published_to_tq_channel(self) -> None:
        """tick 兜底 provisional（source=tick）只走 canonical 展示。"""
        payload = {"symbol": "rb", "final": True, "provisional": True, "source": "tick"}
        assert _tq_source_channels("rb", payload) == []

    def test_missing_source_is_not_published(self) -> None:
        assert _tq_source_channels("rb", {"symbol": "rb", "final": True}) == []

    def test_queue_partitions_by_source(self) -> None:
        """同一 (symbol, interval) 不同来源不合并为一批（避免混写 source 列）。"""
        pending: dict[tuple[str, str, str], list[Bar]] = {}
        bar = _bar_from_row(_row(), "rb", 1, "rb2701")
        _queue_persist_bars(pending, "rb", "1m", [bar], source="ctp")
        _queue_persist_bars(pending, "rb", "1m", [bar], source="tq")
        assert set(pending) == {("rb", "1m", "ctp"), ("rb", "1m", "tq")}


class TestDerivedDirtyMarkers:
    """迟到 1m 派生修复标记：同品种多桶合并、TTL 7 天、坏值容错。"""

    def test_multiple_late_entries_are_merged_not_overwritten(self) -> None:
        client = _FakeRedis()
        key = "autotrade:md:derived_dirty:rb"
        first = {
            "symbol": "rb",
            "late_interval": "5m",
            "late_ts": "2026-11-06T14:56:00",
            "created_at": "2026-11-06T16:31:00",
        }
        second = {
            "symbol": "rb",
            "late_interval": "15m",
            "late_ts": "2026-11-06T14:47:00",
            "created_at": "2026-11-06T16:32:00",
        }
        _record_derived_dirty(client, key, first)
        entries = _record_derived_dirty(client, key, second)

        assert [item["late_interval"] for item in entries] == ["5m", "15m"]
        # 写入的是完整 JSON list，不是只保留最后一条
        stored = json.loads(client.values[key])
        assert stored == entries
        assert {item["late_ts"] for item in stored} == {
            "2026-11-06T14:56:00",
            "2026-11-06T14:47:00",
        }
        # 每条 entry 必须带 symbol/late_interval/late_ts/created_at
        for item in stored:
            assert set(item) == {"symbol", "late_interval", "late_ts", "created_at"}
        assert client.ttls[key] == DERIVED_DIRTY_TTL_SECONDS == 7 * 24 * 3600

    def test_same_bucket_is_deduplicated_and_keeps_first_created_at(self) -> None:
        client = _FakeRedis()
        key = "autotrade:md:derived_dirty:rb"
        entry = {
            "symbol": "rb",
            "late_interval": "5m",
            "late_ts": "2026-11-06T14:56:00",
            "created_at": "2026-11-06T16:31:00",
        }
        _record_derived_dirty(client, key, entry)
        duplicate = {**entry, "created_at": "2026-11-06T16:33:00"}
        entries = _record_derived_dirty(client, key, duplicate)

        assert len(entries) == 1
        assert entries[0]["created_at"] == "2026-11-06T16:31:00"

    def test_corrupt_existing_value_does_not_drop_current_entry(self) -> None:
        client = _FakeRedis()
        key = "autotrade:md:derived_dirty:rb"
        client.values[key] = "{not-json"
        entry = {
            "symbol": "rb",
            "late_interval": "30m",
            "late_ts": "2026-11-06T14:31:00",
            "created_at": "2026-11-06T16:31:00",
        }
        entries = _record_derived_dirty(client, key, entry)

        assert entries == [entry]
        assert client.ttls[key] == DERIVED_DIRTY_TTL_SECONDS

    def test_merge_caps_entries_to_prevent_unbounded_value(self) -> None:
        existing = json.dumps(
            [
                {
                    "symbol": "rb",
                    "late_interval": "5m",
                    "late_ts": f"2026-11-06T14:{minute:02d}:00",
                    "created_at": "2026-11-06T16:31:00",
                }
                for minute in range(5)
            ]
        )
        entry = {
            "symbol": "rb",
            "late_interval": "5m",
            "late_ts": "2026-11-06T15:00:00",
            "created_at": "2026-11-06T16:32:00",
        }
        entries = _merge_derived_dirty_entries(existing, entry, limit=3)

        assert len(entries) == 3
        assert entries[-1]["late_ts"] == "2026-11-06T15:00:00"


class TestGapDirtyMarks:
    """缺根 / late_final / 1m 补写 dirty 闭环。"""

    def test_late_final_gap_marks_dirty(self) -> None:
        marks = _gap_dirty_marks(
            {
                "symbol": "ap",
                "interval": "3m",
                "gap_start": "2026-12-10T14:57:00",
                "late_final": True,
            }
        )
        assert marks == [("3m", datetime(2026, 12, 10, 14, 57), "late_final")]

    def test_missing_minute_gap_marks_dirty(self) -> None:
        marks = _gap_dirty_marks(
            {
                "symbol": "ap",
                "interval": "5m",
                "gap_start": "2026-12-10T14:55:00",
                "late_final": False,
            }
        )
        assert marks == [("5m", datetime(2026, 12, 10, 14, 55), "data_gap")]

    def test_non_derived_and_bad_gap_do_not_mark(self) -> None:
        assert _gap_dirty_marks({"interval": "day", "gap_start": "2026-12-10T00:00:00"}) == []
        assert _gap_dirty_marks({"interval": "1m", "gap_start": "2026-12-10T14:55:00"}) == []
        assert _gap_dirty_marks({"interval": "3m", "gap_start": "bad"}) == []

    def test_mark_dirty_supports_1m_trigger_with_reason(self) -> None:
        client = _FakeRedis()
        entries = tq_stream.mark_dirty(
            client,
            "ap",
            late_interval="1m",
            late_ts=datetime(2026, 12, 10, 14, 59),
            reason="backfill_1m",
        )

        assert len(entries) == 1
        assert entries[0]["late_interval"] == "1m"
        assert entries[0]["late_ts"] == "2026-12-10T14:59:00"
        assert entries[0]["reason"] == "backfill_1m"
        assert client.ttls["autotrade:md:derived_dirty:ap"] == DERIVED_DIRTY_TTL_SECONDS


class TestSeedObservationsDoNotMarkDirty:
    """2026-12-11：seed 历史迟到只记日志，不写 derived_dirty（不进入 repair）。

    seed 已用启动 1m 序列补写水位之后的 final；水位之前（已 final 桶）的
    迟到 1m 以 backfill/build 官方 K 为准，写 dirty 会让每次重启刷 16 key/
    6000 条 ``seed_late_1m``。真正实时迟到仍由 ``_record_late_bars`` 写。
    """

    @staticmethod
    def _aggregator_with_finalized_3m() -> tq_stream.MultiIntervalAggregator:
        # 3m 水位恢复到 09:00 → 09:01 的 1m 落入已 final 桶，登记为迟到
        aggregator = tq_stream.MultiIntervalAggregator("rb")
        aggregator.restore_watermarks({"3m": datetime(2026, 11, 10, 9, 0)})
        return aggregator

    @staticmethod
    def _infos(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.name == "tq_stream" and record.levelno == logging.INFO]

    def test_seed_late_bars_are_logged_without_dirty(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        aggregator = self._aggregator_with_finalized_3m()
        aggregator.seed([_seed_bar("2026-11-10T09:01:00", 3500)])
        late = aggregator.pop_late_bars()
        assert late == [("3m", datetime(2026, 11, 10, 9, 1))]

        writes: list[tuple[str, str, datetime]] = []
        monkeypatch.setattr(
            tq_derived,
            "_record_derived_dirty",
            lambda *args, **_kwargs: writes.append(args),
        )

        with caplog.at_level(logging.INFO, logger="tq_stream"):
            _report_seed_observations("rb", [], late, reporter=LateBarLogReporter())

        # late 已被消费（不会在实时主循环再被当作 live 迟到写 dirty）
        assert aggregator.pop_late_bars() == []
        assert writes == []
        infos = self._infos(caplog)
        assert len(infos) == 1
        message = infos[0].getMessage()
        assert "迟到 1m 1 根" in message
        assert "仅记日志" in message
        assert "已写 dirty" not in message

    def test_normal_seed_startup_has_no_late_and_no_dirty(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        aggregator = tq_stream.MultiIntervalAggregator("rb", {"3m": 3, "5m": 5})
        aggregator.seed([_seed_bar(f"2026-11-10T09:0{minute}:00", 3500) for minute in range(6)])

        writes: list[tuple[str, str, datetime]] = []
        monkeypatch.setattr(
            tq_derived,
            "_record_derived_dirty",
            lambda *args, **_kwargs: writes.append(args),
        )
        with caplog.at_level(logging.INFO, logger="tq_stream"):
            _report_seed_observations(
                "rb",
                aggregator.pop_gaps(),
                aggregator.pop_late_bars(),
                reporter=LateBarLogReporter(),
            )

        assert writes == []
        assert not [record for record in self._infos(caplog) if "迟到 1m" in record.getMessage()]

    def test_live_late_final_still_writes_dirty(self, caplog: pytest.LogCaptureFixture) -> None:
        """实时 on_final 的真迟到仍走 _record_late_bars 写 dirty。"""
        aggregator = self._aggregator_with_finalized_3m()
        aggregator.on_final(
            _seed_bar("2026-11-10T09:01:00", 3500),
            now=datetime(2026, 11, 10, 9, 10),
        )
        late = aggregator.pop_late_bars()
        assert late == [("3m", datetime(2026, 11, 10, 9, 1))]

        client = _FakeRedis()

        def mark_dirty(symbol: str, interval: str, ts: datetime) -> None:
            _record_derived_dirty(
                client,
                f"autotrade:md:derived_dirty:{symbol}",
                {
                    "symbol": symbol,
                    "late_interval": interval,
                    "late_ts": ts.isoformat(),
                    "created_at": "2026-11-10T09:10:00",
                },
            )

        with caplog.at_level(logging.INFO, logger="tq_stream"):
            _record_late_bars(
                "rb",
                "aggregation",
                late,
                mark_dirty=mark_dirty,
                reporter=LateBarLogReporter(),
            )

        key = "autotrade:md:derived_dirty:rb"
        stored = json.loads(client.values[key])
        assert [(item["late_interval"], item["late_ts"]) for item in stored] == [("3m", "2026-11-10T09:01:00")]
        infos = self._infos(caplog)
        assert len(infos) == 1
        assert "已写 dirty" in infos[0].getMessage()


class TestLateBarLogReporter:
    """迟到 1m 日志聚合：多周期汇总成一条 INFO，同 symbol/日期后续降为 DEBUG。"""

    _INTERVALS = ("3m", "5m", "15m", "30m", "60m", "4h")

    @classmethod
    def _late(
        cls,
        *timestamps: datetime,
        intervals: tuple[str, ...] = _INTERVALS,
    ) -> list[tuple[str, datetime]]:
        return [(name, ts) for ts in timestamps for name in intervals]

    @staticmethod
    def _records(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.name == "tq_stream" and record.levelno == level]

    def test_multiple_intervals_emit_single_info(self, caplog: pytest.LogCaptureFixture) -> None:
        reporter = LateBarLogReporter()
        late = self._late(
            datetime(2026, 12, 5, 14, 57),
            datetime(2026, 12, 5, 14, 58),
            datetime(2026, 12, 5, 14, 59),
        )
        with caplog.at_level(logging.DEBUG, logger="tq_stream"):
            reporter.report("ap", "tick_final", late)

        infos = self._records(caplog, logging.INFO)
        assert len(infos) == 1
        assert infos[0].getMessage() == (
            "ap 2026-12-05：迟到 1m 3 根，影响 3m/5m/15m/30m/60m/4h，最新 14:59，已写 dirty"
        )
        debug = self._records(caplog, logging.DEBUG)
        assert len(debug) == 1
        assert "tick_final" in debug[0].getMessage()
        assert "3m@2026-12-05T14:59:00" in debug[0].getMessage()

    def test_second_batch_same_symbol_and_date_is_debug_only(self, caplog: pytest.LogCaptureFixture) -> None:
        reporter = LateBarLogReporter()
        day = datetime(2026, 12, 5, 14, 59)
        with caplog.at_level(logging.DEBUG, logger="tq_stream"):
            reporter.report("ap", "tick_final", self._late(day))
            caplog.clear()
            reporter.report("ap", "aggregation", self._late(day + timedelta(minutes=1)))

        assert self._records(caplog, logging.INFO) == []
        debug = self._records(caplog, logging.DEBUG)
        assert len(debug) == 1
        assert "aggregation" in debug[0].getMessage()

    def test_different_date_emits_info_again(self, caplog: pytest.LogCaptureFixture) -> None:
        reporter = LateBarLogReporter()
        with caplog.at_level(logging.DEBUG, logger="tq_stream"):
            reporter.report("ap", "tick_final", self._late(datetime(2026, 12, 5, 14, 59)))
            reporter.report("ap", "aggregation", self._late(datetime(2026, 12, 6, 9, 0)))

        infos = self._records(caplog, logging.INFO)
        assert len(infos) == 2
        assert infos[0].getMessage().startswith("ap 2026-12-05：")
        assert infos[1].getMessage().startswith("ap 2026-12-06：")

    def test_empty_late_list_logs_nothing(self, caplog: pytest.LogCaptureFixture) -> None:
        reporter = LateBarLogReporter()
        with caplog.at_level(logging.DEBUG, logger="tq_stream"):
            reporter.report("ap", "aggregation", [])

        assert self._records(caplog, logging.INFO) == []
        assert self._records(caplog, logging.DEBUG) == []

    def test_tick_final_late_writes_dirty_key_with_single_info(self, caplog: pytest.LogCaptureFixture) -> None:
        """tick final 路径也必须写 dirty；日志仍按 symbol/日期只汇总一条 INFO。"""
        client = _FakeRedis()
        reporter = LateBarLogReporter()

        def mark_dirty(symbol: str, interval: str, ts: datetime) -> None:
            _record_derived_dirty(
                client,
                f"autotrade:md:derived_dirty:{symbol}",
                {
                    "symbol": symbol,
                    "late_interval": interval,
                    "late_ts": ts.isoformat(),
                    "created_at": "2026-12-05T15:00:00",
                },
            )

        late = self._late(
            datetime(2026, 12, 5, 14, 58),
            datetime(2026, 12, 5, 14, 59),
        )
        with caplog.at_level(logging.DEBUG, logger="tq_stream"):
            _record_late_bars(
                "ap",
                "tick_final",
                late,
                mark_dirty=mark_dirty,
                reporter=reporter,
            )

        key = "autotrade:md:derived_dirty:ap"
        stored = json.loads(client.values[key])
        assert {(item["late_interval"], item["late_ts"]) for item in stored} == {
            (interval, ts.isoformat()) for interval, ts in late
        }
        assert client.ttls[key] == DERIVED_DIRTY_TTL_SECONDS
        infos = self._records(caplog, logging.INFO)
        assert len(infos) == 1
        assert "迟到 1m 2 根" in infos[0].getMessage()

    @pytest.mark.parametrize("source", ["tick_final", "aggregation"])
    def test_day_late_is_logged_but_not_written_dirty(self, caplog: pytest.LogCaptureFixture, source: str) -> None:
        """day 由 backfill 提供、不在修复链内：迟到只记日志，不写 dirty。"""
        calls: list[tuple[str, datetime]] = []
        reporter = LateBarLogReporter()
        late = [("day", datetime(2026, 12, 5, 14, 59))]

        with caplog.at_level(logging.DEBUG, logger="tq_stream"):
            _record_late_bars(
                "ap",
                source,
                late,
                mark_dirty=lambda _symbol, interval, ts: calls.append((interval, ts)),
                reporter=reporter,
            )

        assert calls == []
        infos = self._records(caplog, logging.INFO)
        assert len(infos) == 1
        assert "影响 day" in infos[0].getMessage()

    @pytest.mark.parametrize("source", ["tick_final", "aggregation", "seed"])
    def test_derived_late_still_writes_dirty_when_mixed_with_day(
        self, caplog: pytest.LogCaptureFixture, source: str
    ) -> None:
        """同批 3m + day 只写 3m；day 仅保留在日志汇总里。"""
        calls: list[tuple[str, datetime]] = []
        reporter = LateBarLogReporter()
        ts = datetime(2026, 12, 5, 14, 59)
        late = [("3m", ts), ("day", ts)]

        with caplog.at_level(logging.DEBUG, logger="tq_stream"):
            _record_late_bars(
                "ap",
                source,
                late,
                mark_dirty=lambda _symbol, interval, at: calls.append((interval, at)),
                reporter=reporter,
            )

        assert calls == [("3m", ts)]
        infos = self._records(caplog, logging.INFO)
        assert len(infos) == 1
        assert "影响 3m/day" in infos[0].getMessage()
