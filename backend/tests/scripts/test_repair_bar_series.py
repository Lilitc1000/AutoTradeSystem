"""series 修复脚本测试。

覆盖：dry-run 不写、apply 只补空 series（tq/tdx/ctp/tick 且 contract 非空）、
非空 series 不被改、legacy/无 contract 跳过、窗口外不回写、OHLCV/contract/
source 不变、apply 后仍不收敛非零退出、幂等、manifest 回滚、缺 series 列新增。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from scripts.data import repair_bar_series as script

DAY = date(2026, 12, 8)


def _series_rows() -> list[dict[str, object]]:
    # (ts, source, contract, series)
    rows: list[tuple[str, object, object, object]] = [
        ("2026-12-08 09:00", "tq", "RB2701", None),  # 修：大写 contract → 小写 series
        ("2026-12-08 09:01", "tdx", "rb2702", ""),  # 修：空串
        ("2026-12-08 09:02", "ctp", "rb2703", float("nan")),  # 修：NaN
        ("2026-12-08 09:03", "tick", "rb2704", "  "),  # 修：纯空白
        ("2026-12-08 09:04", "legacy", "rb2705", None),  # 跳过：无来源证据
        ("2026-12-08 09:05", "tq", float("nan"), None),  # 跳过：无 contract
        ("2026-12-08 09:06", "tq", "rb2706", "RB888"),  # 不改：非空（保留原值）
        ("2026-12-08 09:07", "tq", "rb2707", "rb2708"),  # 不改：非空且与 contract 不同
        ("2026-12-01 09:00", "tq", "rb2701", None),  # 窗口外：不回写
    ]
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
            "source": source,
        }
        for index, (ts, source, contract, series) in enumerate(rows)
    ]


def _write_series_file(root: Path, interval: str = "1m") -> Path:
    path = root / "bars" / interval / "rb.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(_series_rows()).to_parquet(path, index=False)
    return path


def _series_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    _write_series_file(root, "1m")
    _write_series_file(root, "15m")
    return root


def _run_series_repair(root: Path, *extra: str) -> int:
    return script.main(
        [
            "--data-root",
            str(root),
            "--start",
            "2026-12-08",
            "--end",
            "2026-12-08",
            "--symbols",
            "rb",
            *extra,
        ]
    )


def test_dry_run_reports_counts_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _series_root(tmp_path)
    before = (root / "bars/1m/rb.parquet").read_bytes()

    assert _run_series_repair(root) == 0

    assert (root / "bars/1m/rb.parquet").read_bytes() == before
    assert not (root / "backups").exists()
    out = capsys.readouterr().out
    assert "filled_rows=8" in out  # 1m 4 行 + 15m 4 行
    assert "blocked_lines=2" not in out
    assert "blocked_rows=4" in out  # 1m 2 行 + 15m 2 行
    assert "blocked_legacy=2" in out
    assert "blocked_no_contract=2" in out
    # dry-run 的 mismatch_after 是“按修复后核对”的可修未修行数（应为 0）。
    assert "mismatch_after=0" in out


def test_apply_fills_only_blank_series_with_evidence(tmp_path: Path) -> None:
    root = _series_root(tmp_path)
    before = pd.read_parquet(root / "bars/1m/rb.parquet")

    assert _run_series_repair(root, "--apply") == 0

    after = pd.read_parquet(root / "bars/1m/rb.parquet")
    series = after["series"].tolist()
    assert series[:4] == ["rb2701", "rb2702", "rb2703", "rb2704"]
    assert pd.isna(series[4])  # legacy：不猜
    assert pd.isna(series[5])  # 无 contract：不猜
    assert series[6] == "RB888"  # 非空 series 原样保留
    assert series[7] == "rb2708"  # 非空 series 原样保留（不按 contract 覆盖）
    # 窗口外不回写
    assert pd.isna(series[8])
    # 不改 OHLCV/contract/source
    for column in ("open", "high", "low", "close", "volume", "open_interest"):
        assert after[column].tolist() == before[column].tolist()
    assert after["contract"].tolist() == before["contract"].tolist()
    assert after["source"].tolist() == before["source"].tolist()


def test_apply_is_idempotent(tmp_path: Path) -> None:
    root = _series_root(tmp_path)
    assert _run_series_repair(root, "--apply") == 0
    first = (root / "bars/1m/rb.parquet").read_bytes()
    backups = list((root / "backups").rglob("manifest.json"))

    assert _run_series_repair(root, "--apply") == 0

    assert (root / "bars/1m/rb.parquet").read_bytes() == first
    assert list((root / "backups").rglob("manifest.json")) == backups


def test_rollback_restores_original_files(tmp_path: Path) -> None:
    root = _series_root(tmp_path)
    before = (root / "bars/1m/rb.parquet").read_bytes()
    assert _run_series_repair(root, "--apply") == 0
    manifest = next((root / "backups").rglob("manifest.json"))

    assert script.main(["--rollback", str(manifest)]) == 0

    assert (root / "bars/1m/rb.parquet").read_bytes() == before


def test_unconverged_apply_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apply 后来源已知仍空（写盘未生效）必须非零退出，供 maintenance FAIL。"""
    root = _series_root(tmp_path)
    monkeypatch.setattr(script, "_atomic_write_table", lambda *_a, **_k: None)

    assert _run_series_repair(root, "--apply") == 3


def test_all_nan_float_series_column_is_filled(tmp_path: Path) -> None:
    """历史文件 series 全是 NaN（float64）也能改成字符串标签，不因类型报错。"""
    root = tmp_path / "data"
    path = root / "bars" / "1m" / "rb.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(_series_rows())
    frame["series"] = float("nan")
    frame.to_parquet(path, index=False)

    assert _run_series_repair(root, "--apply") == 0

    after = pd.read_parquet(path)
    assert after["series"].tolist()[:4] == ["rb2701", "rb2702", "rb2703", "rb2704"]
    assert pd.isna(after["series"].tolist()[4])


def test_missing_series_column_is_added_and_filled(tmp_path: Path) -> None:
    """旧文件无 series 列：新增列，只填窗口内有证据的行，窗口外保持空。"""
    root = tmp_path / "data"
    path = root / "bars" / "1m" / "rb.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(_series_rows()).drop(columns=["series"])
    frame.to_parquet(path, index=False)

    assert _run_series_repair(root, "--apply") == 0

    after = pd.read_parquet(path)
    assert "series" in after.columns
    assert after["series"].tolist()[:4] == ["rb2701", "rb2702", "rb2703", "rb2704"]
    assert pd.isna(after["series"].tolist()[-1])


def test_manifest_records_filled_rows_and_hashes(tmp_path: Path) -> None:
    root = _series_root(tmp_path)
    assert _run_series_repair(root, "--apply") == 0
    manifest = next((root / "backups").rglob("manifest.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))

    assert Path(payload["data_root"]) == root.resolve()
    entries = {entry["relpath"]: entry for entry in payload["entries"]}
    assert entries["bars/1m/rb.parquet"]["filled_rows"] == 4
    assert entries["bars/1m/rb.parquet"]["mismatch_after"] == 0
    assert entries["bars/1m/rb.parquet"]["sha256_before"] != (
        entries["bars/1m/rb.parquet"]["sha256_after"]
    )
