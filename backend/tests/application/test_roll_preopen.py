"""盘前实时换月检测：按 main_contract_history + 实时 TQ 快照在首段前生成事件。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from futures_trading.trading.application.roll import (
    ValidatedRollEvent,
    build_preopen_events,
    run_preopen_detection,
)
from futures_trading.trading.application.roll import service as roll_service
from futures_trading.trading.application.roll.detector import DetectionReport
from futures_trading.trading.application.roll.service import (
    ABNORMAL_PREOPEN_LATE,
    ABNORMAL_PREOPEN_MISSED_FALLBACK,
    MODE_NORMAL,
    MODE_PREOPEN,
    _checked_dedup_key,
    _detection_abnormal_reason,
    _detection_trigger_source,
)
from futures_trading.trading.infrastructure.market_data.contract_chain import MainContractMap


def _mapping() -> MainContractMap:
    return MainContractMap(
        {
            "SH": {"2025-12-04": "SH511", "2025-12-05": "SH511"},
            "PK": {"2025-12-04": "PK503", "2025-12-05": "PK503"},
        }
    )


def test_night_product_preopen_generates_event_for_next_trading_day() -> None:
    # 周五夜盘 21:00 属于下一交易日（周一）的首段。
    events = build_preopen_events(
        datetime(2025, 12, 5, 20, 30),
        mapping=_mapping(),
        resolve=lambda _symbol: "SH601" if _symbol == "SH" else None,
        symbols=["SH"],
    )
    assert len(events) == 1
    event = events[0]
    assert event.symbol == "SH"
    assert event.old_contract == "SH511"
    assert event.new_contract == "SH601"
    assert event.event_ts.replace(tzinfo=None) == datetime(2025, 12, 5, 21, 0)
    assert event.verified is True
    assert event.validation == "ok_live_main_contract"


def test_day_only_product_preopen_generates_event_before_day_session() -> None:
    events = build_preopen_events(
        datetime(2025, 12, 8, 8, 30),
        mapping=_mapping(),
        resolve=lambda symbol: "PK505" if symbol == "PK" else None,
        symbols=["PK"],
    )
    assert len(events) == 1
    assert events[0].old_contract == "PK503"
    assert events[0].new_contract == "PK505"
    assert events[0].event_ts.replace(tzinfo=None) == datetime(2025, 12, 8, 9, 0)


def test_night_product_morning_is_not_first_session_and_is_skipped() -> None:
    # 夜盘品种的日盘 09:00 不是交易日首段（首段在上一夜 21:00），不得在此重复换月。
    events = build_preopen_events(
        datetime(2025, 12, 8, 8, 30),
        mapping=_mapping(),
        resolve=lambda _symbol: "SH601" if _symbol == "SH" else None,
        symbols=["SH"],
    )
    assert events == []


def test_preopen_skips_when_live_main_missing_or_unchanged() -> None:
    unchanged = build_preopen_events(
        datetime(2025, 12, 5, 20, 30),
        mapping=_mapping(),
        resolve=lambda _symbol: "SH511",
        symbols=["SH"],
    )
    missing = build_preopen_events(
        datetime(2025, 12, 5, 20, 30),
        mapping=_mapping(),
        resolve=lambda _symbol: None,
        symbols=["SH"],
    )
    assert unchanged == []
    assert missing == []


def test_preopen_outside_lookahead_returns_empty() -> None:
    events = build_preopen_events(
        datetime(2025, 12, 5, 14, 0),
        mapping=_mapping(),
        resolve=lambda _symbol: "SH601",
        symbols=["SH"],
    )
    assert events == []


def test_post_holiday_first_session_uses_day_anchor() -> None:
    # 测试日历的国庆假期为 10-01..10-07：10-08 是长假后首个交易日，前一夜没有夜盘，
    # 首段应为 09:00 而非 09-30 21:00。
    mapping = MainContractMap({"SH": {"2025-09-30": "SH511"}})
    events = build_preopen_events(
        datetime(2025, 10, 8, 8, 30),
        mapping=mapping,
        resolve=lambda _symbol: "SH601",
        symbols=["SH"],
    )
    assert len(events) == 1
    assert events[0].old_contract == "SH511"
    assert events[0].new_contract == "SH601"
    assert events[0].event_ts.replace(tzinfo=None) == datetime(2025, 10, 8, 9, 0)


def test_grace_window_catches_snapshot_update_at_open() -> None:
    # 21:00 首段开始后才拿到新主力时，5 分钟 grace 内仍生成事件（由服务标记异常）。
    events = build_preopen_events(
        datetime(2025, 12, 5, 21, 0, 30),
        mapping=_mapping(),
        resolve=lambda _symbol: "SH601",
        symbols=["SH"],
    )
    assert len(events) == 1
    assert events[0].event_ts.replace(tzinfo=None) == datetime(2025, 12, 5, 21, 0)


def test_abnormal_reason_classification() -> None:
    event_ts = datetime(2025, 12, 5, 21, 0)
    assert _detection_abnormal_reason(MODE_PREOPEN, event_ts, datetime(2025, 12, 5, 20, 30)) is None
    assert _detection_abnormal_reason(MODE_PREOPEN, event_ts, datetime(2025, 12, 5, 21, 0)) == ABNORMAL_PREOPEN_LATE
    assert (
        _detection_abnormal_reason(MODE_NORMAL, event_ts, datetime(2025, 12, 5, 16, 30))
        == ABNORMAL_PREOPEN_MISSED_FALLBACK
    )
    assert _detection_trigger_source(MODE_PREOPEN) == "live_preopen"
    assert _detection_trigger_source(MODE_NORMAL) == "validated_event"


async def test_run_preopen_detection_uses_preopen_mode_and_filters_hours() -> None:
    calls: list[tuple[Any, ...]] = []

    async def fake_runner(day: Any, *, mode: str, events: Any) -> dict[str, Any]:
        calls.append((day, mode, [e.symbol for e in events]))
        return {"events": 1, "planned": 1, "reused": 0, "manual": 0, "failed": 0, "observations": 0, "errors": 0}

    result = await run_preopen_detection(
        datetime(2025, 12, 5, 20, 30),
        mapping=_mapping(),
        resolve=lambda _symbol: "SH601" if _symbol == "SH" else None,
        symbols=["SH"],
        detection_runner=fake_runner,
    )
    assert calls == [(datetime(2025, 12, 8).date(), MODE_PREOPEN, ["SH"])]
    assert result["planned"] == 1
    assert result["days"] == ["2025-12-08"]

    # 非盘前小时直接短路，不触发扫描/检测。
    calls.clear()
    empty = await run_preopen_detection(
        datetime(2025, 12, 5, 14, 0),
        mapping=_mapping(),
        resolve=lambda _symbol: "SH601",
        symbols=["SH"],
        detection_runner=fake_runner,
    )
    assert empty["events"] == 0
    assert calls == []


async def test_run_detection_preopen_uses_supplied_events_and_separate_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_detect(day: Any, *, event_path: Any = None, events: Any = None) -> DetectionReport:
        captured["events"] = list(events or [])
        captured["event_path"] = event_path
        return DetectionReport(day, (), (), (), len(events or []))

    async def fake_has(_day: Any, _mode: str) -> bool:
        return False

    async def fake_record(_day: Any, mode: str, _summary: dict[str, Any]) -> None:
        captured["mode"] = mode

    monkeypatch.setattr(roll_service, "detect", fake_detect)
    monkeypatch.setattr(roll_service, "_has_checked_watermark", fake_has)
    monkeypatch.setattr(roll_service, "_record_checked", fake_record)
    event = ValidatedRollEvent(
        symbol="SH",
        old_contract="SH511",
        new_contract="SH601",
        event_ts=datetime(2025, 12, 5, 21, 0),
        verified=True,
        validation="ok_live_main_contract",
    )
    summary = await roll_service.run_detection(date(2025, 12, 8), mode=MODE_PREOPEN, events=[event])
    assert captured["events"] == [event]
    assert captured["event_path"] is None
    assert captured["mode"] == MODE_PREOPEN
    assert summary["mode"] == MODE_PREOPEN
    assert summary["events"] == 1
    assert summary["checked"] is True
    assert _checked_dedup_key(date(2025, 12, 8), MODE_PREOPEN) != _checked_dedup_key(date(2025, 12, 8), "normal")
    assert _checked_dedup_key(date(2025, 12, 8), MODE_PREOPEN).endswith(":preopen")
