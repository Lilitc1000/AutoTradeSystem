"""rebuild_roll_events_canonical：历史 TDX 事件保留、近期 mainmap 事件替换。"""

from __future__ import annotations

from datetime import date

from scripts.data import rebuild_roll_events_canonical as script


def _ev(ts: str, old: str, new: str, source: str) -> dict:
    return {
        "ts": ts,
        "old_contract": old,
        "new_contract": new,
        "old_price": "100",
        "new_price": "110",
        "source": source,
        "verified": True,
        "validation": "ok",
    }


def test_merge_preserved_history_keeps_tdx_before_cutoff_and_uses_fresh_after() -> None:
    previous = {
        "rb": [
            _ev("2025-12-30T09:00:00", "rb2601", "rb2605", "tdx_l8_inferred"),
            _ev("2026-01-05T09:00:00", "rb2605", "rb2610", "tq_daily"),
        ],
        "au": [_ev("2024-12-02T09:00:00", "au2502", "au2504", "tdx_l8_inferred")],
    }
    fresh = {
        "rb": [
            _ev("2025-12-30T09:00:00", "rb2601", "rb2605", "main_contract_schedule"),
            _ev("2026-01-05T09:00:00", "rb2605", "rb2610", "main_contract_schedule"),
        ],
        "ag": [_ev("2026-01-05T09:00:00", "ag2602", "ag2604", "main_contract_schedule")],
    }

    merged, history_sources, recent_sources = script._merge_preserved_history(previous, fresh, date(2026, 1, 1))

    assert [(e["ts"], e["source"]) for e in merged["rb"]] == [
        ("2025-12-30T09:00:00", "tdx_l8_inferred"),
        ("2026-01-05T09:00:00", "main_contract_schedule"),
    ]
    assert merged["au"][0]["source"] == "tdx_l8_inferred"
    assert merged["ag"][0]["source"] == "main_contract_schedule"
    assert history_sources == {"tdx_l8_inferred": 2}
    assert recent_sources == {"main_contract_schedule": 2}


def test_filter_recent_event_bar_mismatch_keeps_history_and_valid_recent(monkeypatch) -> None:
    bars = {
        "rb": (
            ["2025-12-30T09:00:00", "2025-12-31T09:00:00", "2026-12-10T09:00:00"],
            ["100", "100", "100"],
            ["100", "100", "100"],
            ["rb2601", "rb2605", "rb2610"],
        )
    }
    monkeypatch.setattr(script, "_load_1m", lambda symbol: bars[symbol])
    events = {
        "rb": [
            _ev("2025-12-30T09:00:00", "rb2601", "rb2605", "tdx_label_inferred"),
            _ev("2026-12-10T09:00:00", "rb2605", "rb2610", "main_contract_schedule"),
            _ev("2026-12-11T09:00:00", "rb2610", "rb2701", "main_contract_schedule"),
        ]
    }
    merged, dropped = script._filter_recent_event_bar_mismatch(events, date(2026, 12, 10))
    assert [e["ts"] for e in merged["rb"]] == ["2025-12-30T09:00:00", "2026-12-10T09:00:00"]
    assert dropped == [
        {
            "symbol": "rb",
            "ts": "2026-12-11T09:00:00",
            "new_contract": "rb2701",
            "bar_contract": "",
        }
    ]


def test_audit_preserved_history_against_1m(monkeypatch) -> None:
    bars = {
        "rb": (
            ["2025-12-30T09:00:00"],
            ["100"],
            ["100"],
            ["rb2605"],
        ),
        "au": (
            ["2024-12-02T21:00:00"],
            ["500"],
            ["500"],
            ["au2502"],
        ),
    }
    monkeypatch.setattr(script, "_load_1m", lambda symbol: bars.get(symbol))
    events = {
        "rb": [
            _ev("2025-12-30T09:00:00", "rb2601", "rb2605", "tdx_l8_inferred"),
            _ev("2026-01-05T09:00:00", "rb2605", "rb2610", "main_contract_schedule"),
        ],
        "au": [
            _ev("2024-12-02T21:00:00", "au2412", "au2502", "tdx_l8_inferred"),
            _ev("2024-12-03T21:00:00", "au2502", "au2504", "tdx_l8_inferred"),
        ],
    }
    audit = script._audit_preserved_history_against_1m(events, date(2026, 1, 1))
    assert audit["checked"] == 2
    assert audit["matched"] == 2
    assert audit["no_bar"] == 1
    assert audit["mismatches"] == []
