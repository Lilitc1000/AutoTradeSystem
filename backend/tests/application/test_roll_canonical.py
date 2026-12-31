"""换月统一事实表：自动回测不再因 raw_5m 别名拒绝，且与 validated 读同一本书。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from futures_trading.trading.application.roll import RollBook
from futures_trading.trading.application.strategy.backtest import backtest_service
from tests.support.rolling import CODE_MEMBERSHIP, make_code_spec

AUTO_POLICY = {
    "mode": "auto_turnover",
    "eligibility_groups": ["RETAIL"],
    "window_trading_days": 20,
    "min_avg_turnover_yuan": 2_000_000_000,
    "evaluation": "after_close",
    "effective": "next_trading_day_first_session",
    "removed_policy": "exit_only",
}


def _write_canonical(tmp_path: Path) -> None:
    events = {
        "rb": [
            {
                "ts": "2025-12-08T09:00:00",
                "old_contract": "rb2511",
                "new_contract": "rb2601",
                "old_price": "3000",
                "new_price": "3100",
                "source": "raw_5m_switch",
                "verified": True,
                "validation": "ok_raw_5m_switch",
            }
        ]
    }
    (tmp_path / "roll_events_validated.json").write_text(json.dumps(events), encoding="utf-8")


def _capture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, params: dict[str, Any]) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def _fake(*_args: Any, **kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(backtest_service, "run_rolling_backtest_job", _fake)
    monkeypatch.setattr(backtest_service, "DATA_ROOT", tmp_path)
    spec = replace(make_code_spec(CODE_MEMBERSHIP, policy=AUTO_POLICY), params=params)
    backtest_service._run_rolling_job(
        "bt-roll-canonical",
        spec,
        progress_callback=lambda _pct: None,
        cancel_check=lambda: False,
    )
    return captured


def test_auto_rolling_job_accepts_raw5m_and_reads_same_canonical_book(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_canonical(tmp_path)
    validated = _capture(monkeypatch, tmp_path, {})
    raw5m = _capture(monkeypatch, tmp_path, {"roll_source": "raw_5m"})
    book_a = validated["roll_book"]
    book_b = raw5m["roll_book"]
    assert isinstance(book_a, RollBook) and isinstance(book_b, RollBook)
    assert [event.ts for event in book_a.events_for("rb")] == [event.ts for event in book_b.events_for("rb")]
    assert [event.new_contract for event in book_a.events_for("rb")] == ["rb2601"]
