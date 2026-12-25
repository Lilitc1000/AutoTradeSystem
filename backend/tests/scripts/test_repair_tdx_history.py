"""repair_tdx_history：TDX 事件写回边界、首根极值清洗与备份。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from scripts.data import repair_tdx_history as script


def _rtd_event(ts: str, old: str, new: str, old_price: float = 100.0, new_price: float = 110.0) -> dict:
    return {
        "ts": ts,
        "roll_date": ts[:10],
        "old_contract": old,
        "new_contract": new,
        "old_price": old_price,
        "new_price": new_price,
        "ts_source": "tdx_1m_first_bar",
        "first_bar_contract": "rbl8",
        "first_open_matches_new": True,
        "is_extra": False,
    }


def _rtd_raw_rtd_event(ts: str, old: str, new: str, old_price: str, new_price: str) -> dict:
    return {
        "ts": ts,
        "old_contract": old,
        "new_contract": new,
        "old_price": old_price,
        "new_price": new_price,
    }


def test_event_obj_maps_validations() -> None:
    l8 = script._event_obj(_rtd_event("2023-01-04T09:00:00", "rb2301", "rb2305"))
    assert l8["source"] == "tdx_l8_inferred"
    assert l8["verified"] is True
    assert l8["validation"] == "ok_tdx_l8_1m_first_bar"
    assert l8["old_price"] == "100.0" and l8["new_price"] == "110.0"

    concrete = _rtd_event("2024-12-11T21:00:00", "AP501", "AP505")
    concrete["first_bar_contract"] = "ap505"
    assert script._event_obj(concrete)["validation"] == "ok_tdx_contract_1m_first_bar"

    l7 = _rtd_event("2023-06-27T09:00:00", "ss2307", "ss2308")
    l7["first_bar_contract"] = "ssl7"
    assert script._event_obj(l7)["validation"] == "ok_tdx_daily_only"

    no_1m = _rtd_event("2023-01-04T09:00:00", "ag2301", "ag2305")
    no_1m["ts_source"] = "daily_fallback"
    no_1m["first_bar_contract"] = ""
    out = script._event_obj(no_1m)
    assert out["validation"] == "ok_tdx_daily_only"
    assert out["verified"] is True


def test_rewrite_events_replaces_only_window_and_preserves_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(script, "DATA_ROOT", tmp_path)
    target = tmp_path / "roll_events_validated.json"
    existing = {
        "rb": [
            _rtd_raw_rtd_event("2023-01-04T09:00:00", "rb2301", "rb2305", "1", "2"),
            _rtd_raw_rtd_event("2025-01-15T09:00:00", "rb2501", "rb2505", "3", "4"),
        ],
        "au": [_rtd_raw_rtd_event("2022-12-15T21:00:00", "au2302", "au2306", "5", "6")],
    }
    target.write_text(json.dumps(existing), encoding="utf-8")
    candidate = tmp_path / "candidates.json"
    candidate.write_text(
        json.dumps(
            {
                "rb": [
                    _rtd_event("2023-01-04T09:00:00", "rb2301", "rb2305", 10.0, 20.0),
                    _rtd_event("2025-01-15T09:00:00", "rb2501", "rb2505", 30.0, 40.0),
                ],
                "extra": [_rtd_event("2022-12-20T09:00:00", "sfl8", "sf2305")],
            }
        ),
        encoding="utf-8",
    )

    dry = script.rewrite_events(
        candidate,
        start_day=date(2022, 12, 5),
        end_day=date(2024, 10, 24),
        apply=False,
        backup_dir=tmp_path / "backup",
        data_root=tmp_path,
    )
    assert dry["counts"]["removed_old"] == 1
    assert dry["counts"]["inserted"] == 2
    assert json.loads(target.read_text(encoding="utf-8")) == existing  # dry-run 不写

    audit = script.rewrite_events(
        candidate,
        start_day=date(2022, 12, 5),
        end_day=date(2024, 10, 24),
        apply=True,
        backup_dir=tmp_path / "backup",
        data_root=tmp_path,
    )
    out = json.loads(target.read_text(encoding="utf-8"))
    # rb：窗口内旧事件被 TDX 新事件替换，窗口外 2025 事件原样保留。
    assert [row["ts"] for row in out["rb"]] == ["2023-01-04T09:00:00", "2025-01-15T09:00:00"]
    assert out["rb"][0]["old_price"] == "10.0"
    assert out["rb"][0]["source"] == "tdx_l8_inferred"
    assert out["rb"][1]["old_price"] == "3"
    # au 不在候选里：原事件不删。
    assert out["au"] == existing["au"]
    assert out["extra"][0]["new_contract"] == "sf2305"
    assert audit["roll_book_events"] == 4
    assert audit["backup"] == ["roll_events_validated.json"]
    assert (tmp_path / "backup" / "roll_events_validated.json").exists()


def _rtd_bar(symbol: str, interval: int, ts: str, o: float, h: float, low: float, c: float) -> dict:
    return {
        "symbol": symbol,
        "interval_minutes": interval,
        "ts": pd.Timestamp(ts),
        "open": o,
        "high": h,
        "low": low,
        "close": c,
        "volume": 1.0,
        "open_interest": 1.0,
        "series": "rbl8",
        "contract": "rbl8",
        "source": "legacy",
    }


def test_clean_first_bars_clamps_1m_and_recomputes_derived_first_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(script, "DATA_ROOT", tmp_path)
    for sub in ("day", "1m", "5m", "30m"):
        (tmp_path / "bars" / sub).mkdir(parents=True, exist_ok=True)
    days = [
        {
            "symbol": "rb",
            "interval_minutes": 1440,
            "ts": pd.Timestamp("2023-01-04"),
            "open": 95.0,
            "high": 100.0,
            "low": 90.0,
            "close": 99.0,
            "volume": 2.0,
            "open_interest": 1.0,
            "series": "rbl8",
            "contract": "rbl8",
            "source": "tdx",
        },
        {
            "symbol": "rb",
            "interval_minutes": 1440,
            "ts": pd.Timestamp("2023-01-05"),
            "open": 95.0,
            "high": 100.0,
            "low": 90.0,
            "close": 99.0,
            "volume": 2.0,
            "open_interest": 1.0,
            "series": "rbl8",
            "contract": "rbl8",
            "source": "tdx",
        },
    ]
    pd.DataFrame(days).to_parquet(tmp_path / "bars" / "day" / "rb.parquet", index=False)
    one = pd.DataFrame(
        [
            _rtd_bar("rb", 1, "2023-01-04 09:00", 95.0, 120.0, 94.0, 96.0),
            _rtd_bar("rb", 1, "2023-01-04 09:01", 96.0, 98.0, 93.0, 97.0),
            _rtd_bar("rb", 1, "2023-01-05 09:00", 95.0, 99.0, 94.0, 96.0),
        ]
    )
    one.to_parquet(tmp_path / "bars" / "1m" / "rb.parquet", index=False)
    # 5m / 30m 首根都继承了 120 的假高点，且首桶内还有正常 98 高点。
    for interval, minutes in (("5m", 5), ("30m", 30)):
        frame = pd.DataFrame(
            [
                _rtd_bar("rb", minutes, "2023-01-04 09:00", 95.0, 120.0, 93.0, 97.0),
                _rtd_bar("rb", minutes, "2023-01-04 09:05", 97.0, 98.0, 94.0, 95.0),
                _rtd_bar("rb", minutes, "2023-01-05 09:00", 95.0, 99.0, 94.0, 96.0),
            ]
        )
        frame.to_parquet(tmp_path / "bars" / interval / "rb.parquet", index=False)

    dry = script.clean_first_bars(
        ["rb"],
        start_day=date(2023, 1, 4),
        end_day=date(2023, 1, 4),
        apply=False,
        backup_dir=tmp_path / "backup",
        data_root=tmp_path,
    )
    assert dry["counts"]["day_first_1m_changed"] == 1
    assert dry["counts"]["derived_bars_changed"] == 2
    assert dry["counts"]["symbols_changed"] == 1
    assert dry["changes_1m"][0]["before_high"] == 120.0
    assert dry["changes_1m"][0]["after_high"] == 96.0
    assert dry["changes_derived"][0]["after_high"] == 98.0
    # dry-run 不写盘。
    assert pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet").iloc[0]["high"] == 120.0

    audit = script.clean_first_bars(
        ["rb"],
        start_day=date(2023, 1, 4),
        end_day=date(2023, 1, 4),
        apply=True,
        backup_dir=tmp_path / "backup",
        data_root=tmp_path,
    )
    one_out = pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet")
    assert one_out.iloc[0]["high"] == 96.0
    assert one_out.iloc[0]["low"] == 94.0  # low 未越界，不动
    assert one_out.iloc[1]["high"] == 98.0  # 后续 1m 不动
    assert one_out.iloc[2]["high"] == 99.0  # 另一交易日不动
    five = pd.read_parquet(tmp_path / "bars" / "5m" / "rb.parquet")
    thirty = pd.read_parquet(tmp_path / "bars" / "30m" / "rb.parquet")
    assert five.iloc[0]["high"] == 98.0 and five.iloc[0]["low"] == 93.0
    assert thirty.iloc[0]["high"] == 98.0 and thirty.iloc[0]["low"] == 93.0
    assert five.iloc[1]["high"] == 98.0
    assert (tmp_path / "backup" / "bars" / "1m" / "rb.parquet").exists()
    assert pd.read_parquet(tmp_path / "backup" / "bars" / "1m" / "rb.parquet").iloc[0]["high"] == 120.0
    assert audit["counts"]["derived_bars_changed"] == 2


def test_repair_contract_labels_rewrites_only_inferred_days_and_keeps_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(script, "DATA_ROOT", tmp_path)
    for interval in ("day", "1m", "5m"):
        (tmp_path / "bars" / interval).mkdir(parents=True, exist_ok=True)
    # 2024-10-30 不在 inference.labels：用 day.contract 回填；2024-10-29 已在推断里。
    pd.DataFrame([{"ts": pd.Timestamp("2024-10-30"), "contract": "rb2505"}]).to_parquet(
        tmp_path / "bars" / "day" / "rb.parquet", index=False
    )
    pd.DataFrame(
        [
            {"ts": pd.Timestamp("2024-10-24 09:00"), "contract": "rbl8", "series": "rbl8", "open": 1.0},
            {"ts": pd.Timestamp("2024-10-24 21:00"), "contract": "rbl8", "series": "rbl8", "open": 2.0},
            {"ts": pd.Timestamp("2024-10-25 09:00"), "contract": "rbl8", "series": "rbl8", "open": 3.0},
            {"ts": pd.Timestamp("2024-10-28 21:00"), "contract": "rb2505", "series": "rbl8", "open": 4.0},
            {"ts": pd.Timestamp("2024-10-29 09:00"), "contract": "rbl8", "series": "rb2505", "open": 5.0},
            {"ts": pd.Timestamp("2024-10-30 09:00"), "contract": "rbl8", "series": "rbl8", "open": 7.0},
        ]
    ).to_parquet(tmp_path / "bars" / "1m" / "rb.parquet", index=False)
    pd.DataFrame(
        [{"ts": pd.Timestamp("2024-10-29 09:05"), "contract": "rbl8", "series": "rbl8", "open": 6.0}]
    ).to_parquet(tmp_path / "bars" / "5m" / "rb.parquet", index=False)
    inference = tmp_path / "inference.json"
    inference.write_text(
        json.dumps(
            {
                "results": {
                    "rb": {
                        "labels": {
                            "2024-10-24": "rb2410",
                            "2024-10-25": "rb2501",
                            "2024-10-28": "rb2501",
                            "2024-10-29": "rb2505",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    dry = script.repair_contract_labels(
        inference,
        start_day=date(2024, 10, 25),
        end_day=date(2024, 10, 31),
        apply=False,
        backup_dir=tmp_path / "backup",
        data_root=tmp_path,
    )
    assert dry["by_interval"] == {"1m": 4, "5m": 1}
    assert dry["rows_changed"] == 5
    assert dry["fallback_days"] == ["rb:2024-10-30=rb2505"]
    # dry-run 不写：10-24 21:00（归属 10-25）仍是旧 contract。
    assert pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet").iloc[1]["contract"] == "rbl8"

    out = script.repair_contract_labels(
        inference,
        start_day=date(2024, 10, 25),
        end_day=date(2024, 10, 31),
        apply=True,
        backup_dir=tmp_path / "backup",
        data_root=tmp_path,
    )
    one = pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet")
    five = pd.read_parquet(tmp_path / "bars" / "5m" / "rb.parquet")
    # 10-24 日盘（归属 10-24）不在窗口，不改；10-24 夜盘归属 10-25，按推断改 rb2501。
    assert one["contract"].tolist() == ["rbl8", "rb2501", "rb2501", "rb2505", "rb2505", "rb2505"]
    assert one["series"].tolist() == ["rbl8", "rbl8", "rbl8", "rbl8", "rb2505", "rbl8"]
    assert five.iloc[0]["contract"] == "rb2505"
    assert out["by_interval"] == {"1m": 4, "5m": 1}
    assert out["fallback_days"] == ["rb:2024-10-30=rb2505"]
    assert (tmp_path / "backup" / "bars" / "1m" / "rb.parquet").exists()
    # 备份保留原始 contract。
    assert pd.read_parquet(tmp_path / "backup" / "bars" / "1m" / "rb.parquet").iloc[1]["contract"] == "rbl8"


def test_clean_first_bars_skips_rows_with_open_close_outside_daily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(script, "DATA_ROOT", tmp_path)
    (tmp_path / "bars" / "day").mkdir(parents=True)
    (tmp_path / "bars" / "1m").mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "symbol": "al",
                "interval_minutes": 1440,
                "ts": pd.Timestamp("2023-08-01"),
                "open": 18500.0,
                "high": 18695.0,
                "low": 18460.0,
                "close": 18500.0,
                "volume": 2.0,
                "open_interest": 1.0,
                "series": "all8",
                "contract": "all8",
                "source": "tdx",
            }
        ]
    ).to_parquet(tmp_path / "bars" / "day" / "al.parquet", index=False)
    pd.DataFrame([_rtd_bar("al", 1, "2023-07-31 21:00", 18420.0, 18460.0, 18420.0, 18460.0)]).to_parquet(
        tmp_path / "bars" / "1m" / "al.parquet", index=False
    )
    audit = script.clean_first_bars(
        ["al"],
        start_day=date(2023, 8, 1),
        end_day=date(2023, 8, 1),
        apply=True,
        backup_dir=tmp_path / "backup",
        data_root=tmp_path,
    )
    assert audit["counts"]["day_first_1m_changed"] == 0
    assert audit["counts"]["skipped_unrepairable_days"] == 1
    assert audit["skipped_unrepairable"][0]["reason"] == "open_close_outside_daily_range"
    # 不写盘：保留原数据，等待人工确认，不伪造修复。
    assert pd.read_parquet(tmp_path / "bars" / "1m" / "al.parquet").iloc[0]["high"] == 18460.0
