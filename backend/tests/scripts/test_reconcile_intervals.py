"""reconcile_intervals v2 单测：session bucket 派生、差异分类与报告输出。

覆盖 2026-11-16 改造的关键口径：
- 大周期分桶/聚合必须走 `bar_aggregation`（60m 跨 10:15 小休息）；
- TDX 1m END→START 归一不重复减 1 分钟；
- 当前日期/未 final 桶排除；
- missing_1m / zero_volume / contract_roll / source_difference 不判 FAIL；
- 报告不含凭据。
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.dtos import Bar
from scripts.data import reconcile_intervals as script


def _at(day: str, hour: int, minute: int = 0) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00")


def _bar(
    ts: datetime,
    close: float,
    *,
    symbol: str = "rb",
    contract: str = "rb2701",
    volume: int = 10,
) -> Bar:
    return Bar(
        symbol=symbol,
        interval_minutes=1,
        ts=ts,
        open=Price(Decimal(str(close - 1))),
        high=Price(Decimal(str(close + 1))),
        low=Price(Decimal(str(close - 2))),
        close=Price(Decimal(str(close))),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal(1000)),
        contract=contract,
    )


def _row(
    close: float,
    *,
    volume: float = 10,
    contract: str = "rb2701",
    oi: float | None = 1000,
) -> dict[str, object]:
    return {
        "ts": None,
        "source": "tdx",
        "open": close - 1,
        "high": close + 1,
        "low": close - 2,
        "close": close,
        "volume": volume,
        "open_interest": oi,
        "contract": contract,
    }


class TestSourceSplit:
    def test_split_sources_by_open_interest(self) -> None:
        frame = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-11-10 09:00", "2026-11-10 09:01"]),
                "open_interest": [None, 1234.0],
            }
        )
        tdx, tq = script.split_sources(frame)
        assert list(tdx["ts"].dt.strftime("%H:%M")) == ["09:00"]
        assert list(tq["ts"].dt.strftime("%H:%M")) == ["09:01"]

    def test_tdx_end_stamps_shift_one_minute_only_when_requested(self) -> None:
        frame = pd.DataFrame({"ts": pd.to_datetime(["2026-11-10 09:01"])})
        assert list(script.normalize_tdx_end_to_start(frame, end_stamps=False)["ts"]) == [
            pd.Timestamp("2026-11-10 09:01")
        ]
        shifted = script.normalize_tdx_end_to_start(frame, end_stamps=True)
        assert list(shifted["ts"]) == [pd.Timestamp("2026-11-10 09:00")]


class TestDeriveBuckets:
    def test_60m_crosses_small_break(self) -> None:
        minutes = list(range(0, 15)) + list(range(30, 60))
        bars = [_bar(_at("2026-11-10", 10, minute), 3500 + minute) for minute in minutes]
        facts, counts, _, _ = script.derive_buckets(
            bars,
            "rb",
            60,
            cutoff=_at("2026-11-16", 15, 0),
            oi_timestamps={bar.ts for bar in bars},
        )
        assert list(facts) == [_at("2026-11-10", 10, 0)]
        fact = facts[_at("2026-11-10", 10, 0)]
        assert fact.missing_1m == 0  # 10:15–10:29 是小节休息，不算缺口
        assert fact.row["open"] == 3499.0
        assert fact.row["high"] == 3560.0
        assert fact.row["low"] == 3498.0
        assert fact.row["close"] == 3559.0
        assert fact.row["volume"] == 450.0
        assert counts.get("missing_1m", 0) == 0

    def test_missing_1m_is_recorded_per_bucket(self) -> None:
        bars = [
            _bar(_at("2026-11-10", 9, minute), 3500 + minute)
            for minute in (0, 1, 3, 4)
        ]
        facts, _, _, _ = script.derive_buckets(
            bars,
            "rb",
            5,
            cutoff=_at("2026-11-16", 15, 0),
            oi_timestamps={bar.ts for bar in bars},
        )
        assert facts[_at("2026-11-10", 9, 0)].missing_1m == 1

    def test_current_day_and_unfinished_bucket_excluded(self) -> None:
        bars = [
            _bar(_at("2026-11-10", 9, minute), 3500 + minute) for minute in range(5)
        ]
        same_day, counts, _, _ = script.derive_buckets(
            bars,
            "rb",
            5,
            cutoff=_at("2026-11-10", 15, 0),
            oi_timestamps={bar.ts for bar in bars},
        )
        assert same_day == {}
        assert counts["current_day"] == 1

        before_final, counts, _, _ = script.derive_buckets(
            bars,
            "rb",
            5,
            cutoff=_at("2026-11-10", 9, 2),
            oi_timestamps={bar.ts for bar in bars},
        )
        assert before_final == {}
        assert counts["current_day"] == 1

    def test_non_session_1m_is_session_boundary(self) -> None:
        bars = [_bar(_at("2026-11-10", 12, 0), 3500)]
        facts, counts, examples, _ = script.derive_buckets(
            bars,
            "rb",
            5,
            cutoff=_at("2026-11-16", 15, 0),
            oi_timestamps={bar.ts for bar in bars},
        )
        assert facts == {}
        assert counts["session_boundary"] == 1
        assert examples["session_boundary"][0]["detail"] == "1m 落在非交易桶"


class TestCompareClassification:
    def _facts(
        self,
        *,
        missing_1m: int = 0,
        contracts: tuple[str, ...] = ("rb2701",),
    ) -> dict[datetime, script.BucketFact]:
        ts = _at("2026-11-10", 9, 0)
        return {
            ts: script.BucketFact(
                ts=ts,
                row=_row(3500),
                missing_1m=missing_1m,
                contracts=contracts,
                oi_present=True,
            )
        }

    def _compare(
        self,
        primary: dict[datetime, dict[str, object]],
        secondary: dict[datetime, dict[str, object]],
        *,
        facts: dict[datetime, script.BucketFact] | None = None,
        default_category: str = "aggregation_mismatch",
        drop: set[str] | None = None,
    ) -> dict[str, object]:
        return script.compare_maps(
            primary,
            secondary,
            minutes=5,
            facts=facts,
            default_category=default_category,
            tolerance=1e-3,
            example_limit=3,
            drop=drop or set(),
        )

    def test_identical_rows_pass(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare({ts: _row(3500)}, {ts: _row(3500)})
        assert result["status"] == "PASS"
        assert result["common_rows"] == 1

    def test_missing_1m_is_warn_not_fail(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare(
            {ts: _row(3500)},
            {ts: _row(3501)},
            facts=self._facts(missing_1m=1),
        )
        assert result["categories"]["missing_1m"] == 1
        assert result["status"] == "WARN"

    def test_zero_volume_is_warn_not_fail(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare(
            {ts: _row(3500, volume=0)},
            {ts: _row(3500, volume=10)},
        )
        assert result["categories"]["zero_volume"] == 1
        assert result["status"] == "WARN"

    def test_contract_roll_is_warn_not_fail(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare(
            {ts: _row(3500)},
            {ts: _row(3600)},
            facts=self._facts(contracts=("rb2701", "rb2705")),
        )
        assert result["categories"]["contract_roll"] == 1
        assert result["status"] == "WARN"

    def test_aggregation_mismatch_fails(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare({ts: _row(3500)}, {ts: _row(3501)})
        assert result["categories"]["aggregation_mismatch"] == 1
        assert result["status"] == "FAIL"

    def test_source_difference_never_fails(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare(
            {ts: _row(3500)},
            {ts: _row(3600, contract="rb2610")},
            default_category="source_difference",
        )
        assert result["categories"]["source_difference"] == 1
        assert result["status"] == "WARN"

    def test_drop_filters_warn_category(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare(
            {ts: _row(3500)},
            {ts: _row(3501)},
            facts=self._facts(missing_1m=1),
            drop={"missing_1m"},
        )
        assert result["categories"]["missing_1m"] == 1
        assert result["status"] == "PASS"

    def test_only_side_missing_1m_is_classified(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare(
            {ts: _row(3500)},
            {},
            facts=self._facts(missing_1m=2),
        )
        assert result["only_primary"] == 1
        assert result["categories"]["missing_1m"] == 1

    def test_only_secondary_is_missing_1m_not_aggregation_failure(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare({}, {ts: _row(3500)})
        assert result["only_secondary"] == 1
        assert result["categories"]["missing_1m"] == 1
        assert result["status"] == "WARN"

    def test_only_secondary_in_overlap_stays_source_difference(self) -> None:
        ts = _at("2026-11-10", 9, 0)
        result = self._compare({}, {ts: _row(3500)}, default_category="source_difference")
        assert result["categories"]["source_difference"] == 1
        assert result["status"] == "WARN"


class TestReport:
    def test_sanitize_redacts_tq_credentials(self, monkeypatch) -> None:
        monkeypatch.setenv("TQ_USER", "user-secret")
        monkeypatch.setenv("TQ_PASS", "pass-secret")
        text = script._sanitize("login user-secret pass-secret failed")  # noqa: SLF001
        assert "user-secret" not in text
        assert "pass-secret" not in text
        assert "<redacted>" in text

    def test_write_reports_outputs_json_and_markdown_without_credentials(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("TQ_PASS", "pass-secret")
        report = {
            "generated_at": "2026-11-16T14:00:00",
            "mode": {
                "dry_run": False,
                "compare_tq": True,
                "tdx_end_stamps": False,
                "include_current_day": False,
                "days": 30,
                "start": None,
                "end": "2026-11-16T14:00:00",
                "intervals": ["5m", "15m", "60m"],
                "drop": [],
            },
            "method": {},
            "symbols": {},
            "summary": {
                "status": {"PASS": 0, "WARN": 0, "FAIL": 0, "BLOCKED": 1, "SKIP": 2},
                "categories": {category: 0 for category in script.CATEGORIES},
                "symbols_processed": 0,
                "symbols_skipped": ["rb"],
                "zones": {
                    zone: {
                        "status": {"PASS": 0, "WARN": 0, "FAIL": 0, "BLOCKED": 0, "SKIP": 0},
                        "categories": {category: 0 for category in script.CATEGORIES},
                    }
                    for zone in script.ZONES
                },
            },
        }
        monkeypatch.setattr(
            script, "datetime", type("Fixed", (), {"now": staticmethod(lambda: datetime(2026, 11, 16, 14, 0, 0))})
        )
        args = type(
            "Args",
            (),
            {"output_dir": str(tmp_path), "tag": "test"},
        )()
        json_path, md_path = script.write_reports(report, args)  # type: ignore[arg-type]
        assert json_path.exists() and md_path.exists()
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        assert payload["summary"]["status"]["BLOCKED"] == 1
        assert "pass-secret" not in json_path.read_text(encoding="utf-8")
        markdown = md_path.read_text(encoding="utf-8")
        assert "BLOCKED" in markdown
        assert "source_difference" in markdown
