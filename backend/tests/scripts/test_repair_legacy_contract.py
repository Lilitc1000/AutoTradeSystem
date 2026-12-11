"""repair_legacy_contract：dry-run/apply 只改 contract、备份可回滚、证据不足 BLOCKED。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from scripts.data import repair_legacy_contract as script


def _write_legacy_bars(root: Path, interval: str, symbol: str, frame: pd.DataFrame) -> Path:
    path = root / "bars" / interval / f"{symbol}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)
    return path


def _minute_frame(symbol: str = "AP", series: str = "apl8") -> pd.DataFrame:
    close = [100.0, 101.0, 102.0, 103.0, 104.0]
    return pd.DataFrame(
        {
            "symbol": [symbol] * 5,
            "interval_minutes": [1] * 5,
            "ts": pd.to_datetime([f"2026-12-07 09:0{i}:00" for i in range(5)]),
            "open": close,
            "high": [value + 0.5 for value in close],
            "low": [value - 0.5 for value in close],
            "close": close,
            "volume": [10.0] * 5,
            "open_interest": [1000.0] * 5,
            "series": [series] * 5,
            "contract": [series] * 5,
            "source": ["legacy"] * 5,
        }
    )


def _legacy_day_frame(contract: str = "ap701", symbol: str = "AP") -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": [symbol],
            "interval_minutes": [1440],
            "ts": pd.to_datetime(["2026-12-07"]),
            "open": [100.0],
            "high": [105.0],
            "low": [99.0],
            "close": [104.0],
            "volume": [50.0],
            "open_interest": [2000.0],
            "series": [contract],
            "contract": [contract],
            "source": ["tq"],
        }
    )


@pytest.fixture(autouse=True)
def _natural_trading_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """脚本只关心分组；测试用合成日期，避免依赖真实交易日历缓存。"""
    monkeypatch.setattr(script, "trading_day_of", lambda ts: ts.date())


def test_dry_run_writes_nothing_and_reports_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    path = _write_legacy_bars(root, "1m", "AP", _minute_frame())
    _write_legacy_bars(root, "day", "AP", _legacy_day_frame())
    before = path.read_bytes()
    report_path = tmp_path / "report.json"

    code = script.main(
        [
            "--start",
            "2026-12-07",
            "--end",
            "2026-12-07",
            "--symbols",
            "AP",
            "--data-root",
            str(root),
            "--dry-run",
            "--report-json",
            str(report_path),
        ]
    )

    assert code == 0
    assert path.read_bytes() == before
    report = json.loads(report_path.read_text())
    assert report["summary"]["changed_rows"] == 5
    assert report["planned"][0]["contract"] == "ap701"
    assert "-" in capsys.readouterr().out or report["blocked"] == []


def test_apply_only_changes_contract_and_rollback_restores(tmp_path: Path) -> None:
    root = tmp_path / "data"
    path = _write_legacy_bars(root, "1m", "AP", _minute_frame())
    _write_legacy_bars(root, "day", "AP", _legacy_day_frame())
    before = pd.read_parquet(path)

    code = script.main(
        [
            "--start",
            "2026-12-07",
            "--end",
            "2026-12-07",
            "--symbols",
            "AP",
            "--data-root",
            str(root),
            "--apply",
        ]
    )

    assert code == 0
    after = pd.read_parquet(path)
    assert list(after["contract"]) == ["ap701"] * 5
    # series/source/OHLCV 原样保留
    for column in ("series", "source", "open", "high", "low", "close", "volume"):
        assert list(after[column]) == list(before[column])

    manifest = next((root / "backups" / "legacy-contract-repair").glob("*/manifest.json"))
    assert script.main(["--rollback", str(manifest)]) == 0
    restored = pd.read_parquet(path)
    pd.testing.assert_frame_equal(restored, before)


def test_continuous_day_contract_is_blocked_not_guessed(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _write_legacy_bars(root, "1m", "AP", _minute_frame())
    _write_legacy_bars(root, "day", "AP", _legacy_day_frame("apl8"))
    report_path = tmp_path / "report.json"

    code = script.main(
        [
            "--start",
            "2026-12-07",
            "--end",
            "2026-12-07",
            "--symbols",
            "AP",
            "--data-root",
            str(root),
            "--dry-run",
            "--report-json",
            str(report_path),
        ]
    )

    assert code == 0
    report = json.loads(report_path.read_text())
    assert report["summary"]["changed_rows"] == 0
    assert report["blocked"][0]["reason"] == "day_contract_not_concrete"


def test_apply_midway_failure_keeps_manifest_for_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apply 中途异常：已改文件必须已写入 manifest，仍可 rollback（INV-D-7）。"""
    root = tmp_path / "data"
    ap_path = _write_legacy_bars(root, "1m", "AP", _minute_frame())
    _write_legacy_bars(root, "day", "AP", _legacy_day_frame())
    _write_legacy_bars(root, "1m", "RB", _minute_frame("RB", "rbl8"))
    _write_legacy_bars(root, "day", "RB", _legacy_day_frame("rb2601", symbol="RB"))
    ap_before = pd.read_parquet(ap_path)

    real_apply = script._apply_file
    calls = {"count": 0}

    def flaky_apply(
        path: Path, data_root: Path, backup_dir: Path, targets: dict[int, str]
    ) -> dict[str, Any] | None:
        calls["count"] += 1
        if calls["count"] == 2:  # AP 成功后，处理 RB 时模拟写盘失败
            raise OSError("模拟写盘失败")
        return real_apply(path, data_root, backup_dir, targets)

    monkeypatch.setattr(script, "_apply_file", flaky_apply)

    code = script.main(
        [
            "--start",
            "2026-12-07",
            "--end",
            "2026-12-07",
            "--data-root",
            str(root),
            "--apply",
        ]
    )

    assert code == 2
    manifests = list(
        (root / "backups" / "legacy-contract-repair").glob("*/manifest.json")
    )
    assert len(manifests) == 1
    payload = json.loads(manifests[0].read_text())
    assert [entry["relpath"] for entry in payload["entries"]] == ["bars/1m/AP.parquet"]
    # 已改的 AP 能按 manifest 完整回滚
    assert script.main(["--rollback", str(manifests[0])]) == 0
    pd.testing.assert_frame_equal(pd.read_parquet(ap_path), ap_before)


def test_rollback_aborts_when_target_modified_after_apply(tmp_path: Path) -> None:
    """apply 后目标被其它写入修改时，回滚必须中止，不能覆盖丢失。"""
    root = tmp_path / "data"
    path = _write_legacy_bars(root, "1m", "AP", _minute_frame())
    _write_legacy_bars(root, "day", "AP", _legacy_day_frame())

    assert (
        script.main(
            [
                "--start",
                "2026-12-07",
                "--end",
                "2026-12-07",
                "--symbols",
                "AP",
                "--data-root",
                str(root),
                "--apply",
            ]
        )
        == 0
    )
    manifest = next(
        (root / "backups" / "legacy-contract-repair").glob("*/manifest.json")
    )
    modified = pd.read_parquet(path)
    modified.loc[0, "close"] = 999.0
    modified.to_parquet(path, index=False)

    assert script.main(["--rollback", str(manifest)]) == 2
    # 目标保持 apply 后的其它写入，未被备份覆盖
    assert float(pd.read_parquet(path)["close"].iloc[0]) == 999.0


def test_loose_window_includes_previous_trading_day_night(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """粗剪起点必须取交易日窗口（周一 = 周五 21:00），不能只减自然日。"""
    window_start = pd.Timestamp("2026-12-04 21:00").to_pydatetime()
    window_end = pd.Timestamp("2026-12-09 15:00").to_pydatetime()
    monkeypatch.setattr(
        script, "day_window", lambda _symbol, _day: (window_start, window_end)
    )

    start, end = script._loose_window("AP", date(2026, 12, 7), date(2026, 12, 9))

    assert start == window_start
    assert end == window_end


def test_scan_symbol_covers_friday_night_assigned_to_monday(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """12-07 交易日窗口含 12-04 21:00 夜盘：粗剪不得漏掉该段。"""
    rows = [
        (f"2026-12-04 22:0{i}:00", 100.0 + i) for i in range(5)
    ] + [(f"2026-12-07 09:0{i}:00", 105.0 + i) for i in range(5)]
    frame = pd.DataFrame(
        {
            "symbol": ["AP"] * 10,
            "interval_minutes": [1] * 10,
            "ts": pd.to_datetime([row[0] for row in rows]),
            "open": [row[1] for row in rows],
            "high": [row[1] + 0.5 for row in rows],
            "low": [row[1] - 0.5 for row in rows],
            "close": [row[1] for row in rows],
            "volume": [10.0] * 10,
            "open_interest": [1000.0] * 10,
            "series": ["apl8"] * 10,
            "contract": ["apl8"] * 10,
            "source": ["legacy"] * 10,
        }
    )
    day = pd.DataFrame(
        {
            "symbol": ["AP"],
            "interval_minutes": [1440],
            "ts": pd.to_datetime(["2026-12-07"]),
            "open": [100.0],
            "high": [109.5],
            "low": [99.5],
            "close": [109.0],
            "volume": [100.0],
            "open_interest": [2000.0],
            "series": ["ap701"],
            "contract": ["ap701"],
            "source": ["tq"],
        }
    )
    root = tmp_path / "data"
    path = _write_legacy_bars(root, "1m", "AP", frame)
    _write_legacy_bars(root, "day", "AP", day)

    def _fake_trading_day(ts: pd.Timestamp) -> Any:
        if ts.date() == date(2026, 12, 4):
            return date(2026, 12, 7)
        return ts.date()

    monkeypatch.setattr(script, "trading_day_of", _fake_trading_day)
    monkeypatch.setattr(
        script,
        "day_window",
        lambda _symbol, _day: (
            pd.Timestamp("2026-12-04 21:00").to_pydatetime(),
            pd.Timestamp("2026-12-09 15:00").to_pydatetime(),
        ),
    )

    planned, blocked, targets = script._scan_symbol(
        path, date(2026, 12, 7), date(2026, 12, 9)
    )

    assert blocked == []
    assert planned[0]["trading_day"] == "2026-12-07"
    assert planned[0]["changed_rows"] == 10
    assert len(targets) == 10
