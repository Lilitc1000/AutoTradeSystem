"""P2-12 历史 Parquet contract 大小写修复脚本测试。

覆盖：dry-run 不写、apply 只改 contract 列、manifest 备份、原子回滚、
备份校验失败 fail-closed、无 contract 列跳过。
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from scripts.repair import normalize_parquet_contract_case as script


def _write_bars(
    root: Path,
    interval: str,
    symbol: str,
    contracts: list[str | None],
    *,
    with_contract: bool = True,
) -> Path:
    path = root / "bars" / interval / f"{symbol}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = len(contracts)
    data = {
        "symbol": [symbol] * rows,
        "interval_minutes": [1] * rows,
        "ts": pd.to_datetime(["2026-01-02 09:00", "2026-01-02 09:01", "2026-01-02 09:02"][:rows]),
        "open": [3000.0 + index for index in range(rows)],
        "high": [3001.0 + index for index in range(rows)],
        "low": [2999.0 + index for index in range(rows)],
        "close": [3000.5 + index for index in range(rows)],
        "volume": [10 + index for index in range(rows)],
        "open_interest": [100 + index for index in range(rows)],
    }
    if with_contract:
        data["contract"] = contracts
    pd.DataFrame(data).to_parquet(path, index=False)
    return path


def test_dry_run_reports_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    path = _write_bars(root, "1m", "rb", ["RB2701", "RBL8", None])
    before = path.read_bytes()

    code = script.main(["--data-root", str(root), "--dry-run"])

    assert code == 0
    assert path.read_bytes() == before
    output = capsys.readouterr().out
    assert "[1m]" in output
    assert "changed_rows=2" in output
    assert "RB2701" in output
    assert "未写入任何文件" in output


def test_apply_only_changes_contract_and_rollback_restores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    backup_root = tmp_path / "backup"
    path = _write_bars(root, "1m", "rb", ["RB2701", "RBL8", "rb2705"])
    before_bytes = path.read_bytes()
    before = pd.read_parquet(path)

    code = script.main(
        [
            "--data-root",
            str(root),
            "--apply",
            "--backup-root",
            str(backup_root),
        ]
    )

    assert code == 0
    after = pd.read_parquet(path)
    assert list(after["contract"]) == ["rb2701", "rbl8", "rb2705"]
    # 行情值逐列不变
    for column in (
        "symbol",
        "interval_minutes",
        "ts",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "open_interest",
    ):
        assert list(after[column]) == list(before[column]), column

    manifests = list(backup_root.glob("*/manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["canonical_case"] == "lower"
    assert len(manifest["entries"]) == 1
    entry = manifest["entries"][0]
    assert entry["relpath"] == "bars/1m/rb.parquet"
    assert entry["changed_rows"] == 2
    assert entry["sha256_before"] != entry["sha256_after"]
    assert (manifests[0].parent / entry["backup"]).exists()
    capsys.readouterr()

    code = script.main(["--rollback", str(manifests[0])])

    assert code == 0
    assert path.read_bytes() == before_bytes
    assert list(pd.read_parquet(path)["contract"]) == ["RB2701", "RBL8", "rb2705"]


def test_clean_file_creates_no_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    backup_root = tmp_path / "backup"
    _write_bars(root, "day", "rb", ["rb2701", "rbl8", None])

    code = script.main(
        ["--data-root", str(root), "--apply", "--backup-root", str(backup_root)]
    )

    assert code == 0
    assert not backup_root.exists()
    assert "没有需要修改" in capsys.readouterr().out


def test_rollback_rejects_tampered_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    backup_root = tmp_path / "backup"
    path = _write_bars(root, "1m", "rb", ["RB2701"])
    assert script.main(["--data-root", str(root), "--apply", "--backup-root", str(backup_root)]) == 0
    applied = path.read_bytes()
    manifest_path = next(backup_root.glob("*/manifest.json"))
    entry = json.loads(manifest_path.read_text(encoding="utf-8"))["entries"][0]
    backup_path = manifest_path.parent / entry["backup"]
    backup_path.write_bytes(b"tampered")

    code = script.main(["--rollback", str(manifest_path)])

    assert code == 2
    assert path.read_bytes() == applied
    assert "备份校验失败" in capsys.readouterr().out


def test_file_without_contract_column_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    path = _write_bars(root, "min1", "rb", [None], with_contract=False)
    before = path.read_bytes()

    code = script.main(["--data-root", str(root), "--dry-run"])

    assert code == 0
    assert path.read_bytes() == before
    output = capsys.readouterr().out
    assert "[min1]" in output
    assert "changed_rows=0" in output
