"""backfill：day 缺口检测与 ExHq 后 TQ 定向回退接线（不触网、不跑子进程）。"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from scripts.data import backfill


def _bf_write_day(path: Path, ts: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "symbol": ["rb"],
            "interval_minutes": [1440],
            "ts": pd.to_datetime([ts]),
            "open": [1.0],
            "high": [1.0],
            "low": [1.0],
            "close": [1.0],
            "volume": [1.0],
            "open_interest": [1.0],
        }
    ).to_parquet(path, index=False)


class TestFindDayGaps:
    def test_only_missing_target_day_symbols_are_returned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(backfill, "ROOT", tmp_path)
        monkeypatch.setattr(backfill, "known_symbols", lambda: ["rb", "hc", "cu", "jr"])
        _bf_write_day(tmp_path / "day" / "rb.parquet", "2026-12-18")
        _bf_write_day(tmp_path / "day" / "hc.parquet", "2026-12-17")  # 只有前一日，仍缺目标日

        assert backfill.find_day_gaps("2026-12-18") == ["hc", "cu"]


class TestTqDayFallbackWire:
    def test_remaining_day_gaps_call_tq_and_pass_target_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[list[str], date]] = []

        def _run(symbols: list[str], target: date, **_kwargs: object) -> dict[str, int]:
            calls.append((symbols, target))
            return {"filled": len(symbols)}

        monkeypatch.setattr(backfill, "find_day_gaps", lambda _target: ["hc"])
        monkeypatch.setattr(backfill.tq_day_backfill, "run", _run)

        counts = backfill.run_tq_day_fallback("2026-12-18")

        assert counts == {"filled": 1}
        assert calls == [(["hc"], date(2026, 12, 18))]

    def test_no_day_gaps_skips_tq(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backfill, "find_day_gaps", lambda _target: [])

        def _must_not_run(*_args: object, **_kwargs: object) -> dict[str, int]:
            raise AssertionError("无 day 缺口不得调用 TQ")

        monkeypatch.setattr(backfill.tq_day_backfill, "run", _must_not_run)
        assert backfill.run_tq_day_fallback("2026-12-18") == {}

    def test_fallback_unknown_exception_is_deferred_not_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _UnlistedRunError(Exception):
            pass

        monkeypatch.setattr(backfill, "find_day_gaps", lambda _target: ["hc"])

        def _boom(*_args: object, **_kwargs: object) -> dict[str, int]:
            raise _UnlistedRunError("tq boom")

        monkeypatch.setattr(backfill.tq_day_backfill, "run", _boom)

        assert backfill.run_tq_day_fallback("2026-12-18") == {"deferred": 1, "error": 1}

    def test_cli_fallback_only_flag_dispatches_target_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr(sys, "argv", ["backfill.py", "--tq-day-fallback-only", "--target-day", "2026-12-18"])
        monkeypatch.setattr(backfill, "_run_tq_day_fallback_only", lambda target: calls.append(str(target)) or 0)

        assert backfill.main() == 0
        assert calls == ["2026-12-18"]

    def test_fallback_only_rejects_missing_or_non_trading_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backfill, "is_trading_day", lambda _day: False)
        assert backfill._run_tq_day_fallback_only(None) == 2
        assert backfill._run_tq_day_fallback_only("2026-12-18") == 2

    def test_fallback_only_runs_target_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr(backfill, "is_trading_day", lambda _day: True)
        monkeypatch.setattr(backfill, "run_tq_day_fallback", lambda target: calls.append(target) or {})

        assert backfill._run_tq_day_fallback_only("2026-12-18") == 0
        assert calls == ["2026-12-18"]

    @pytest.mark.parametrize(
        ("counts", "expected"),
        [
            ({"filled": 2, "existing": 1, "deferred": 0}, 0),
            ({"filled": 0, "existing": 0, "deferred": 2}, 1),
            ({"deferred": 0, "error": 1}, 1),
            ({"filled": 1, "deferred": 1, "failed": 1}, 1),
        ],
    )
    def test_fallback_only_exit_code_reflects_counts(
        self, monkeypatch: pytest.MonkeyPatch, counts: dict[str, int], expected: int
    ) -> None:
        monkeypatch.setattr(backfill, "is_trading_day", lambda _day: True)
        monkeypatch.setattr(backfill, "run_tq_day_fallback", lambda _target: counts)

        assert backfill._run_tq_day_fallback_only("2026-12-18") == expected
