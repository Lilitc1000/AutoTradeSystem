"""verify_data OHLC 校验（F-93）：缺列/NaN/None/全 null 入 Report 且不崩。"""

from __future__ import annotations

import pandas as pd
import pytest

from scripts.data import verify_data
from scripts.data.verify_data import Report, _check_ohlc


def _rows() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts": pd.to_datetime(["2026-10-22 09:00", "2026-10-22 09:01"]),
            "open": [3000.0, 3002.0],
            "high": [3005.0, 3006.0],
            "low": [2995.0, 3000.0],
            "close": [3002.0, 3004.0],
            "volume": [100.0, 120.0],
        }
    )


def test_normal_rows_produce_no_issue() -> None:
    rep = Report()
    _check_ohlc(rep, "rb", "1m", _rows())
    assert rep.issues == []


def test_missing_column_is_reported_not_raised() -> None:
    rep = Report()
    _check_ohlc(rep, "rb", "1m", _rows().drop(columns=["volume"]))
    assert any("缺列" in m and "volume" in m for m in rep.issues)


def test_nan_values_are_reported() -> None:
    df = _rows()
    df.loc[1, "high"] = float("nan")
    rep = Report()
    _check_ohlc(rep, "rb", "1m", df)
    assert any("NaN/None" in m for m in rep.issues)


def test_all_null_high_low_is_reported_without_type_error() -> None:
    df = _rows()
    # object dtype + None：旧实现会比较 object 列触发 TypeError
    df["high"] = pd.Series([None, None], dtype=object)
    df["low"] = pd.Series([None, None], dtype=object)
    rep = Report()
    _check_ohlc(rep, "rb", "1m", df)
    assert any("high/low 全为 null" in m for m in rep.issues)


def _verify_with_frame(
    monkeypatch: pytest.MonkeyPatch, df: pd.DataFrame
) -> Report:
    """只跑 1m 周期，load_bars_df 返回被测坏帧（不做文件 IO）。"""
    monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"1m": 1})
    monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: df)
    rep = Report()
    verify_data.verify_symbol("rb", rep, "2026-10-22", check_cross=False)
    return rep


def test_verify_symbol_missing_close_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rep = _verify_with_frame(monkeypatch, _rows().drop(columns=["close"]))
    assert any("缺列" in m and "close" in m for m in rep.issues)


def test_verify_symbol_missing_ts_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rep = _verify_with_frame(monkeypatch, _rows().drop(columns=["ts"]))
    assert any("缺列 ts" in m for m in rep.issues)


def test_verify_symbol_all_null_close_object_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    df = _rows()
    df["close"] = pd.Series([None, None], dtype=object)
    rep = _verify_with_frame(monkeypatch, df)
    assert any("NaN/None" in m for m in rep.issues)
