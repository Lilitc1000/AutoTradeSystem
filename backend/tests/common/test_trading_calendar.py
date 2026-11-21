"""交易日历测试：缓存刷新/过期回退/fail-closed、周末/春节/国庆/跨年。

不访问网络：fetcher 与缓存路径全部注入；进程内缓存由 conftest autouse fixture 清理。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from futures_trading.common import trading_calendar as cal

NOW = datetime(2026, 11, 10, 10, 0)  # 周二（2026 年内，缓存需覆盖 2026）

# 断言用到的日期都在此集合中：元旦、春节（2/16~2/20）、劳动节、国庆（10/1~10/7）
HOLIDAYS = [
    f"{year}-{suffix}"
    for year in (2025, 2026, 2027)
    for suffix in (
        "01-01",
        "02-16",
        "02-17",
        "02-18",
        "02-19",
        "02-20",
        "05-01",
        "10-01",
        "10-02",
        "10-03",
        "10-04",
        "10-05",
        "10-06",
        "10-07",
    )
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离宿主机上的 URL 覆盖，保证默认数据源断言稳定。"""
    monkeypatch.delenv(cal.HOLIDAY_URL_ENV, raising=False)


def _write_cache(
    path: Path,
    *,
    fetched_at: datetime,
    holidays: list[str] | None = None,
    source: str | None = None,
) -> None:
    path.write_text(
        json.dumps(
            {
                "source": source or cal.DEFAULT_HOLIDAY_URL,
                "fetched_at": fetched_at.isoformat(timespec="seconds"),
                "holidays": holidays if holidays is not None else HOLIDAYS,
            }
        ),
        encoding="utf-8",
    )


def _fetcher(
    payload: list[str] | None = None, error: Exception | None = None
) -> tuple[Callable[[str], object], list[str]]:
    calls: list[str] = []

    def fetch(url: str) -> object:
        calls.append(url)
        if error is not None:
            raise error
        return payload if payload is not None else HOLIDAYS

    return fetch, calls


def _load(path: Path, fetcher: Callable[[str], object] | None = None) -> bool:
    fetch = fetcher or _fetcher()[0]
    return cal.is_trading_day(
        date(2026, 11, 9), cache_path=path, fetcher=fetch, now=NOW
    )


class TestCacheLifecycle:
    def test_missing_cache_fetches_and_writes(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        fetch, calls = _fetcher()

        assert _load(path, fetch) is True
        assert calls == [cal.DEFAULT_HOLIDAY_URL]
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["source"] == cal.DEFAULT_HOLIDAY_URL
        assert payload["fetched_at"] == NOW.isoformat(timespec="seconds")
        assert set(payload["holidays"]) == set(HOLIDAYS)

    def test_expired_cache_is_refreshed(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW - timedelta(days=31))
        fetch, calls = _fetcher()

        assert _load(path, fetch) is True
        assert calls == [cal.DEFAULT_HOLIDAY_URL]
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["fetched_at"] == NOW.isoformat(timespec="seconds")

    def test_fresh_cache_does_not_hit_network(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW - timedelta(days=5))
        fetch, calls = _fetcher()

        assert _load(path, fetch) is True
        assert calls == []

    def test_expired_cache_falls_back_when_network_fails(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW - timedelta(days=31))
        fetch, calls = _fetcher(error=OSError("network down"))

        assert _load(path, fetch) is True
        assert calls == [cal.DEFAULT_HOLIDAY_URL]
        # 原缓存保留（不写坏文件），下次仍可继续使用
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["fetched_at"] == (NOW - timedelta(days=31)).isoformat(
            timespec="seconds"
        )

    def test_missing_cache_and_network_failure_fails_closed(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        fetch, _ = _fetcher(error=OSError("network down"))

        with pytest.raises(cal.TradingCalendarError, match="不可用"):
            _load(path, fetch)

    def test_source_not_covering_current_year_fails_closed(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        fetch, _ = _fetcher(payload=["2025-01-01", "2025-10-01"])

        with pytest.raises(cal.TradingCalendarError, match="不覆盖当前年份"):
            _load(path, fetch)
        assert not path.exists()  # 覆盖不足不得落盘

    def test_corrupt_cache_is_refreshed(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        path.write_text("{not-json", encoding="utf-8")
        fetch, calls = _fetcher()

        assert _load(path, fetch) is True
        assert calls == [cal.DEFAULT_HOLIDAY_URL]

    def test_url_env_override(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        url = "https://example.test/holiday.json"
        monkeypatch.setenv(cal.HOLIDAY_URL_ENV, url)
        path = tmp_path / "calendar.json"
        fetch, calls = _fetcher()

        assert _load(path, fetch) is True
        assert calls == [url]
        assert json.loads(path.read_text(encoding="utf-8"))["source"] == url

    def test_concurrent_refresh_keeps_cache_valid(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        fetch, calls = _fetcher()

        def worker(_: int) -> bool:
            return _load(path, fetch)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(16)))

        assert results == [True] * 16
        assert calls == [cal.DEFAULT_HOLIDAY_URL]  # 进程内锁保证只刷新一次
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert len(payload["holidays"]) == len(set(HOLIDAYS))


class TestTradingDayRules:
    def test_weekday_is_trading_day(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.is_trading_day(date(2026, 11, 9), cache_path=path, now=NOW) is True

    def test_weekend_is_not_trading_day(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.is_trading_day(date(2026, 11, 7), cache_path=path, now=NOW) is False
        assert cal.is_trading_day(date(2026, 11, 8), cache_path=path, now=NOW) is False

    def test_adjusted_workday_saturday_is_still_closed(self, tmp_path: Path) -> None:
        """调休上班的周六不是期货交易日。"""
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.is_trading_day(date(2026, 10, 10), cache_path=path, now=NOW) is False

    def test_spring_festival_and_national_day_are_closed(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.is_trading_day(date(2026, 2, 17), cache_path=path, now=NOW) is False
        assert cal.is_trading_day(date(2026, 10, 5), cache_path=path, now=NOW) is False

    def test_previous_next_across_year(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)

        assert cal.previous_trading_day(date(2026, 1, 1), cache_path=path, now=NOW) == date(
            2025, 12, 31
        )
        assert cal.next_trading_day(
            date(2025, 12, 31), cache_path=path, now=NOW
        ) == date(2026, 1, 2)
        assert cal.previous_trading_day(date(2026, 10, 8), cache_path=path, now=NOW) == date(
            2026, 9, 30
        )

    def test_out_of_range_date_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)

        with pytest.raises(cal.TradingCalendarError, match="不覆盖 2030"):
            cal.is_trading_day(date(2030, 1, 1), cache_path=path, now=NOW)
        with pytest.raises(cal.TradingCalendarError, match="不覆盖 1999"):
            cal.previous_trading_day(date(1999, 1, 4), cache_path=path, now=NOW)


class TestTradingDayOf:
    """21:00 夜盘/周五/节前归属：全项目唯一交易日 helper。"""

    def test_night_session_rolls_to_next_trading_day(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.trading_day_of(
            datetime(2026, 11, 9, 21, 0), cache_path=path, now=NOW
        ) == date(2026, 11, 10)
        assert cal.trading_day_of(
            datetime(2026, 11, 10, 0, 30), cache_path=path, now=NOW
        ) == date(2026, 11, 10)
        assert cal.trading_day_of(
            datetime(2026, 11, 10, 20, 59), cache_path=path, now=NOW
        ) == date(2026, 11, 10)

    def test_friday_night_rolls_to_next_monday(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.trading_day_of(
            datetime(2026, 11, 13, 21, 0), cache_path=path, now=NOW
        ) == date(2026, 11, 16)
        assert cal.trading_day_of(
            datetime(2026, 11, 14, 1, 0), cache_path=path, now=NOW
        ) == date(2026, 11, 16)

    def test_pre_holiday_night_rolls_to_first_day_after_break(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.trading_day_of(
            datetime(2026, 9, 30, 21, 0), cache_path=path, now=NOW
        ) == date(2026, 10, 8)

    def test_calendar_unavailable_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)

        def _raise(*_args: object, **_kwargs: object) -> bool:
            raise cal.TradingCalendarError("日历不可用")

        monkeypatch.setattr(cal, "is_trading_day", _raise)
        with pytest.raises(cal.TradingCalendarError):
            cal.trading_day_of(datetime(2026, 11, 10, 9, 0), cache_path=path, now=NOW)


class TestHolidayMarginDay:
    def test_last_trading_day_before_break_is_holiday_margin_day(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.is_holiday_margin_day(date(2026, 9, 30), cache_path=path, now=NOW) is True
        # 周五次日周末休市，同样属于节前最后交易日。
        assert cal.is_holiday_margin_day(date(2026, 11, 13), cache_path=path, now=NOW) is True

    def test_normal_and_holiday_days_are_not_holiday_margin_day(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert cal.is_holiday_margin_day(date(2026, 11, 12), cache_path=path, now=NOW) is False
        assert cal.is_holiday_margin_day(date(2026, 10, 8), cache_path=path, now=NOW) is False
        # 非交易日不是“节前最后交易日”（调用方不应据此加保证金）。
        assert cal.is_holiday_margin_day(date(2026, 10, 5), cache_path=path, now=NOW) is False


class TestLatestCompletedTradingDay:
    def _latest(self, path: Path, now: datetime) -> date:
        return cal.latest_completed_trading_day(now=now, cache_path=path)

    def test_after_close_returns_today(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert self._latest(path, datetime(2026, 11, 6, 16, 30)) == date(2026, 11, 6)

    def test_before_close_returns_previous(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert self._latest(path, datetime(2026, 11, 6, 15, 0)) == date(2026, 11, 5)

    def test_weekend_dawn_returns_friday(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert self._latest(path, datetime(2026, 11, 7, 1, 0)) == date(2026, 11, 6)

    def test_holiday_returns_previous_trading_day(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert self._latest(path, datetime(2026, 10, 1, 16, 30)) == date(2026, 9, 30)

    def test_spring_festival_returns_last_before_break(self, tmp_path: Path) -> None:
        path = tmp_path / "calendar.json"
        _write_cache(path, fetched_at=NOW)
        assert self._latest(path, datetime(2026, 2, 17, 17, 0)) == date(2026, 2, 13)
