"""contract 标签修复脚本测试。

覆盖：dry-run 不写、apply 只改 contract（series/source/OHLCV 不变）、
夜盘按交易日归属、映射缺失 blocked 不猜、派生周期同步修正、manifest 回滚、
``--days`` 默认窗口、默认全部 known_symbols（无映射/NO_SOURCE 跳过）、
apply 后仍有 mismatch 时非零退出、重复 apply 幂等。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from scripts.data import repair_bar_contract_labels as script

TODAY = date(2026, 12, 29)


def _write_label_bars(
    root: Path,
    interval: str,
    rows: list[dict[str, object]],
    symbol: str = "rb",
) -> Path:
    path = root / "bars" / interval / f"{symbol}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(path, index=False)
    return path


def _label_rows() -> list[dict[str, object]]:
    return [
        {
            "symbol": "rb",
            "interval_minutes": 1,
            "ts": pd.Timestamp(ts),
            "open": 3000.0 + index,
            "high": 3001.0 + index,
            "low": 2999.0 + index,
            "close": 3000.5 + index,
            "volume": 10.0 + index,
            "open_interest": 100.0 + index,
            "series": series,
            "contract": contract,
            "source": "tdx",
        }
        for index, (ts, series, contract) in enumerate(
            [
                ("2026-12-22 21:00", "rbl8", "rbl8"),  # 夜盘归 12-23 交易日
                ("2026-12-23 09:00", "rb2612", "rb2612"),
                ("2026-12-24 09:00", "rb2705", "rb2701"),
                ("2026-12-24 09:01", "rb2705", "rb2705"),
            ]
        )
    ]


def _write_mapping(root: Path, mapping: dict[str, dict[str, str]]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main_contract_history.json").write_text(json.dumps(mapping), encoding="utf-8")


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    _write_mapping(
        root,
        {"rb": {"2026-12-23": "RB2701", "2026-12-24": "RB2705"}},
    )
    _write_label_bars(root, "1m", _label_rows())
    _write_label_bars(root, "15m", _label_rows())
    return root


def test_dry_run_reports_without_writing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _root(tmp_path)
    before = (root / "bars/1m/rb.parquet").read_bytes()

    code = script.main(["--data-root", str(root), "--start", "2026-12-23", "--end", "2026-12-24", "--symbols", "rb"])

    assert code == 0
    assert (root / "bars/1m/rb.parquet").read_bytes() == before
    output = capsys.readouterr().out
    assert "changed_rows=6" in output  # 1m 3 行 + 15m 3 行
    assert "blocked_rows=0" in output
    assert not (root / "backups").exists()


def test_apply_only_changes_contract_and_keeps_other_columns(tmp_path: Path) -> None:
    root = _root(tmp_path)
    before = pd.read_parquet(root / "bars/1m/rb.parquet")

    code = script.main(
        [
            "--data-root",
            str(root),
            "--start",
            "2026-12-23",
            "--end",
            "2026-12-24",
            "--symbols",
            "rb",
            "--apply",
        ]
    )

    assert code == 0
    after = pd.read_parquet(root / "bars/1m/rb.parquet")
    assert after["contract"].tolist() == ["rb2701", "rb2701", "rb2705", "rb2705"]
    for column in ("open", "high", "low", "close", "volume", "open_interest"):
        assert after[column].tolist() == before[column].tolist()
    assert after["series"].tolist() == before["series"].tolist()
    assert after["source"].tolist() == before["source"].tolist()
    derived = pd.read_parquet(root / "bars/15m/rb.parquet")
    assert derived["contract"].tolist() == ["rb2701", "rb2701", "rb2705", "rb2705"]
    assert derived["open"].tolist() == before["open"].tolist()


def test_apply_is_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _root(tmp_path)
    args = [
        "--data-root",
        str(root),
        "--start",
        "2026-12-23",
        "--end",
        "2026-12-24",
        "--symbols",
        "rb",
    ]
    assert script.main([*args, "--apply"]) == 0
    capsys.readouterr()

    assert script.main(args) == 0

    output = capsys.readouterr().out
    assert "changed_rows=0" in output


def test_missing_mapping_is_blocked_and_apply_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """映射缺失的 blocked 行不计 mismatch，但 apply 必须非零退出并列出 symbol/day。"""
    root = _root(tmp_path)
    _write_mapping(root, {"rb": {"2026-12-23": "RB2701"}})  # 缺 12-24

    code = script.main(
        [
            "--data-root",
            str(root),
            "--start",
            "2026-12-23",
            "--end",
            "2026-12-24",
            "--symbols",
            "rb",
            "--apply",
        ]
    )

    assert code == 4
    after = pd.read_parquet(root / "bars/1m/rb.parquet")
    # 12-08 两行映射缺失：blocked、原值保留；12-07 两行修正
    assert after["contract"].tolist() == ["rb2701", "rb2701", "rb2701", "rb2705"]
    captured = capsys.readouterr()
    assert "blocked=2" in captured.out
    assert "rb@2026-12-24" in captured.err
    assert "blocked" in captured.err


def test_dry_run_with_blocked_rows_still_reports_without_failing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """dry-run 只报告 blocked，不因映射缺失失败（确认影响面后再 apply）。"""
    root = _root(tmp_path)
    _write_mapping(root, {"rb": {"2026-12-23": "RB2701"}})

    code = script.main(
        [
            "--data-root",
            str(root),
            "--start",
            "2026-12-23",
            "--end",
            "2026-12-24",
            "--symbols",
            "rb",
        ]
    )

    assert code == 0
    output = capsys.readouterr().out
    assert "blocked_rows=4" in output
    assert "rb@2026-12-24" in output


def test_apply_manifest_rollback_restores_bytes(tmp_path: Path) -> None:
    root = _root(tmp_path)
    original = (root / "bars/1m/rb.parquet").read_bytes()

    assert (
        script.main(
            [
                "--data-root",
                str(root),
                "--start",
                "2026-12-23",
                "--end",
                "2026-12-24",
                "--symbols",
                "rb",
                "--apply",
            ]
        )
        == 0
    )
    manifest = next((root / "backups/contract-labels").glob("*/manifest.json"))
    assert (root / "bars/1m/rb.parquet").read_bytes() != original

    assert script.main(["--rollback", str(manifest)]) == 0

    assert (root / "bars/1m/rb.parquet").read_bytes() == original


def test_apply_pre_cutover_is_refused_without_override(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """历史 TDX 段（<2026-12-10）禁止用 TQ mainmap apply；需显式应急开关。"""
    root = _root(tmp_path)
    before = (root / "bars/1m/rb.parquet").read_bytes()

    code = script.main(
        [
            "--data-root",
            str(root),
            "--start",
            "2026-12-07",
            "--end",
            "2026-12-08",
            "--symbols",
            "rb",
            "--apply",
        ]
    )

    assert code == 2
    output = capsys.readouterr().out
    assert "历史" in output and "--allow-pre-cutover" in output
    assert (root / "bars/1m/rb.parquet").read_bytes() == before


def test_days_window_defaults_to_recent_days(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """不显式给窗口时，默认最近 7 天（--days 默认）；today 可注入以稳定测试。"""
    root = _root(tmp_path)

    code = script.main(["--data-root", str(root), "--symbols", "rb"], today=TODAY)

    assert code == 0
    output = capsys.readouterr().out
    assert "changed_rows=6" in output
    assert "mismatch_after=0" in output


def test_days_and_explicit_window_are_mutually_exclusive(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(SystemExit):
        script.main(
            [
                "--data-root",
                str(root),
                "--days",
                "7",
                "--start",
                "2026-12-23",
                "--end",
                "2026-12-24",
            ]
        )


def test_default_symbols_skip_no_mapping_without_failing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """默认全部 known_symbols：映射缺失的品种跳过，不当作错误。"""
    root = _root(tmp_path)

    code = script.main(["--data-root", str(root), "--apply"], today=TODAY)

    assert code == 0
    output = capsys.readouterr().out
    assert "skipped_no_mapping=" in output
    assert "[错误] 映射文件无这些品种" not in output
    after = pd.read_parquet(root / "bars/1m/rb.parquet")
    assert after["contract"].tolist() == ["rb2701", "rb2701", "rb2705", "rb2705"]


def test_no_source_symbol_is_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """显式传入 NO_SOURCE 品种也应跳过，不读/不改它的文件。"""
    root = tmp_path / "data"
    _write_mapping(root, {"JR": {"2026-12-23": "JR2701"}})
    path = _write_label_bars(root, "1m", _label_rows(), symbol="JR")
    before = path.read_bytes()

    code = script.main(["--data-root", str(root), "--symbols", "JR", "--apply"], today=TODAY)

    assert code == 0
    output = capsys.readouterr().out
    assert "NO_SOURCE=1" in output
    assert "未写入任何文件" in output
    assert path.read_bytes() == before


def test_apply_reports_mismatch_after_when_write_does_not_converge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """写入未生效（模拟失败）时 apply 后仍 mismatch，必须非零退出。"""
    root = _root(tmp_path)
    original = (root / "bars/1m/rb.parquet").read_bytes()
    monkeypatch.setattr(script, "_atomic_write_table", lambda *_a, **_k: None)

    code = script.main(["--data-root", str(root), "--symbols", "rb", "--apply"], today=TODAY)

    assert code == 3
    assert "mismatch_after=" in capsys.readouterr().out
    assert (root / "bars/1m/rb.parquet").read_bytes() == original


def test_unknown_symbol_mapping_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _root(tmp_path)
    code = script.main(["--data-root", str(root), "--start", "2026-12-23", "--end", "2026-12-24", "--symbols", "rb,hc"])
    assert code == 2
    assert "映射文件无这些品种" in capsys.readouterr().out
