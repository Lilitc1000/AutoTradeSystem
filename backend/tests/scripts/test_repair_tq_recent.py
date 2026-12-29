"""repair_tq_recent 纯函数测试：窗口/合约映射/forming 过滤/旧行保留。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pandas as pd

from futures_trading.common.beijing_time import CST
from scripts.data import repair_tq_recent as script


def _rtq_epoch(ts: datetime) -> int:
    return int(pd.Timestamp(ts).tz_localize(CST.key).tz_convert("UTC").value)


def _rtq_frame(rows: list[tuple[datetime, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "datetime": _rtq_epoch(ts),
                "open": price,
                "high": price + 1,
                "low": price - 1,
                "close": price + 0.5,
                "volume": 10,
                "close_oi": 100,
            }
            for ts, price in rows
        ]
    )


class _RtqContractMap:
    def contract_for(self, _symbol: str, ts: datetime) -> str | None:
        return "rb2701" if ts >= datetime(2026, 12, 9, 21, 0) else None


def test_build_tq_window_filters_start_day_and_maps_concrete_contract() -> None:
    frame = _rtq_frame(
        [
            (datetime(2026, 12, 9, 14, 59), 100.0),
            (datetime(2026, 12, 9, 21, 0), 101.0),
            (datetime(2026, 12, 10, 9, 0), 102.0),
            (datetime(2026, 12, 10, 14, 59), 103.0),
        ]
    )
    out, stats = script.build_tq_window(
        frame, "rb", _RtqContractMap(), start_day=date(2026, 12, 10), now=datetime(2026, 12, 10, 15, 5)
    )

    assert stats["window_short"] is False
    assert stats["rows"] == 3
    assert out["ts"].astype(str).tolist() == [
        "2026-12-09 21:00:00",
        "2026-12-10 09:00:00",
        "2026-12-10 14:59:00",
    ]
    assert set(out["source"]) == {"tq"}
    assert set(out["contract"]) == {"rb2701"}
    assert set(out["series"]) == {"rb2701"}
    assert set(out["open_interest"]) == {100.0}


def test_build_tq_window_drops_forming_last_bar() -> None:
    frame = _rtq_frame([(datetime(2026, 12, 10, 14, 58), 100.0), (datetime(2026, 12, 10, 14, 59), 101.0)])
    out, stats = script.build_tq_window(
        frame, "rb", _RtqContractMap(), start_day=date(2026, 12, 10), now=datetime(2026, 12, 10, 14, 59, 30)
    )

    assert stats["dropped_forming"] == 1
    assert out["ts"].astype(str).tolist() == ["2026-12-10 14:58:00"]


def test_build_tq_window_marks_short_coverage() -> None:
    frame = _rtq_frame([(datetime(2026, 12, 10, 9, 0), 100.0)])
    out, stats = script.build_tq_window(
        frame, "rb", _RtqContractMap(), start_day=date(2026, 12, 10), now=datetime(2026, 12, 10, 15, 5)
    )

    assert stats["window_short"] is False
    frame = _rtq_frame([(datetime(2026, 12, 11, 9, 0), 100.0)])
    out2, stats2 = script.build_tq_window(
        frame, "rb", _RtqContractMap(), start_day=date(2026, 12, 10), now=datetime(2026, 12, 11, 15, 5)
    )
    assert stats2["window_short"] is True
    assert out2.empty


def test_find_non_tq_symbols_selects_only_window_with_non_tq(tmp_path: Path) -> None:
    root = tmp_path / "bars" / "1m"
    root.mkdir(parents=True)
    pd.DataFrame(
        [
            {"ts": pd.Timestamp("2026-12-09 14:59"), "source": "tdx"},
            {"ts": pd.Timestamp("2026-12-09 21:00"), "source": "tq"},
            {"ts": pd.Timestamp("2026-12-10 09:00"), "source": "tick"},
        ]
    ).to_parquet(root / "rb.parquet", index=False)
    pd.DataFrame(
        [
            {"ts": pd.Timestamp("2026-12-09 21:00"), "source": "tq"},
            {"ts": pd.Timestamp("2026-12-10 09:00"), "source": "tq"},
        ]
    ).to_parquet(root / "jm.parquet", index=False)
    pd.DataFrame([{"ts": pd.Timestamp("2026-12-10 09:00"), "source": None}]).to_parquet(
        root / "CF.parquet", index=False
    )

    selected = script.find_non_tq_symbols(["rb", "jm", "CF", "missing"], date(2026, 12, 10), data_root=tmp_path)

    # rb: 窗口内有 tick；CF: 窗口内缺 source 视为 legacy；jm 纯 tq 且窗口前 tdx 不算。
    assert selected == ["rb", "CF"]


def _rtq_fresh(ts: str, close: float, contract: str = "rb2701") -> dict[str, object]:
    return {
        "symbol": "rb",
        "interval_minutes": 1,
        "ts": pd.Timestamp(ts),
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1.0,
        "open_interest": 1.0,
        "series": contract,
        "contract": contract,
        "source": "tq",
    }


def test_merge_repaired_1m_drops_whole_start_trading_day_including_night() -> None:
    existing = pd.DataFrame(
        [
            _rtq_fresh("2026-12-09 14:59:00", 100.0, "rbl8"),
            _rtq_fresh("2026-12-09 21:00:00", 101.0, "rbl8"),
            _rtq_fresh("2026-12-10 09:00:00", 102.0, "rbl8"),
            _rtq_fresh("2026-12-10 09:01:00", 900.0, "rbl8"),
        ]
    )
    existing.loc[[1, 2, 3], "source"] = ["legacy", "tdx", "tick"]
    fresh = pd.DataFrame([_rtq_fresh("2026-12-09 21:00:00", 201.0), _rtq_fresh("2026-12-10 09:00:00", 202.0)])

    combined = script.merge_repaired_1m(existing, fresh, start_day=date(2026, 12, 10))

    # fresh 最新 ts 之后的 09:01 是修复期间实时写入的新行，必须保留，不能被回退删掉。
    assert combined["ts"].astype(str).tolist() == [
        "2026-12-09 14:59:00",
        "2026-12-09 21:00:00",
        "2026-12-10 09:00:00",
        "2026-12-10 09:01:00",
    ]
    assert combined["source"].tolist() == ["tq", "tq", "tq", "tick"]
    assert combined["close"].tolist() == [100.0, 201.0, 202.0, 900.0]
    # 旧段 12-09 日盘行保留原标签与来源。
    assert combined["contract"].iloc[0] == "rbl8"


def test_main_refuses_start_before_history_cutover() -> None:
    """TQ recent repair 只能用于 2026-12-10 起的近期窗口，历史 TDX 段拒绝。"""
    assert script.main(["--start-day", "2026-12-09"]) == 2
