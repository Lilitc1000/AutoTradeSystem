"""换月事件交易日归属（21:00 夜盘归下一交易日）与日历 fail-closed 单测。"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from futures_trading.common.trading_calendar import TradingCalendarError
from futures_trading.trading.application.roll import (
    ValidatedRollEvent,
    detector,
    event_trading_day,
)


def _td_event(ts: str, *, old: str = "rb2701", new: str = "rb2705") -> ValidatedRollEvent:
    return ValidatedRollEvent(
        symbol="rb",
        old_contract=old,
        new_contract=new,
        event_ts=datetime.fromisoformat(ts),
        verified=True,
        validation="ok",
    )


class TestTradingDayAttribution:
    def test_21_clock_belongs_to_next_trading_day_and_0900_to_same_day(self) -> None:
        assert event_trading_day(datetime(2026, 12, 17, 21, 0)) == date(2026, 12, 18)
        assert event_trading_day(datetime(2026, 12, 18, 9, 0)) == date(2026, 12, 18)
        assert event_trading_day(datetime(2026, 12, 18, 9, 30)) == date(2026, 12, 18)
        assert event_trading_day(datetime(2026, 12, 17, 9, 30)) == date(2026, 12, 17)

    def test_aware_input_converted_to_cst_not_double_shifted(self) -> None:
        aware = datetime(2026, 12, 17, 13, 0, tzinfo=ZoneInfo("UTC"))  # CST 21:00
        assert detector.event_trading_day(aware) == date(2026, 12, 18)

    def test_latest_events_filters_by_trading_day(self) -> None:
        night = _td_event("2026-12-17T21:00:00")
        day_open = _td_event("2026-12-18T09:00:00")

        assert detector._latest_events([night, day_open], date(2026, 12, 18)) == [night, day_open]
        assert detector._latest_events([night, day_open], date(2026, 12, 17)) == []

    def test_conflict_groups_night_and_day_of_same_trading_day(self) -> None:
        night = _td_event("2026-12-17T21:00:00", new="rb2705")
        day_open = _td_event("2026-12-18T09:30:00", new="rb2710")
        window = detector._latest_events([night, day_open], date(2026, 12, 18))

        assert len(window) == 2
        assert detector._conflicted_symbols(window) == {"rb"}

    def test_different_trading_days_do_not_conflict(self) -> None:
        yesterday = _td_event("2026-12-17T09:00:00", new="rb2705")
        today = _td_event("2026-12-18T09:00:00", new="rb2710")

        assert detector._conflicted_symbols([yesterday, today]) == set()

    def test_calendar_unavailable_is_fail_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(_moment: datetime) -> date:
            raise TradingCalendarError("no calendar")

        monkeypatch.setattr(detector, "event_trading_day", _boom)
        with pytest.raises(TradingCalendarError, match="no calendar"):
            detector._latest_events([_td_event("2026-12-18T09:00:00")], date(2026, 12, 18))
