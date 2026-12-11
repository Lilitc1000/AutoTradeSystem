"""repair_bar_metadata：只补 symbol/interval_minutes，其它列不动且可回滚。"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from scripts.data import repair_bar_metadata as script


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": [None, "AP", "", None],
            "interval_minutes": [3.0, float("nan"), None, 3.0],
            "ts": pd.to_datetime(
                [
                    "2026-12-10 09:00:00",
                    "2026-12-10 09:03:00",
                    "2026-12-10 09:06:00",
                    "2026-12-10 09:09:00",
                ]
            ),
            "open": [100.0, 101.0, 102.0, 103.0],
            "high": [101.0, 102.0, 103.0, 104.0],
            "low": [99.0, 100.0, 101.0, 102.0],
            "close": [100.5, 101.5, 102.5, 103.5],
            "volume": [10.0, 20.0, 30.0, 40.0],
            "open_interest": [1000.0, 1001.0, 1002.0, 1003.0],
            "series": ["ap705"] * 4,
            "contract": ["ap705"] * 4,
            "source": ["tq"] * 4,
        }
    )


def _write_meta_file(root: Path, interval: str = "3m", symbol: str = "AP") -> Path:
    path = root / "bars" / interval / f"{symbol}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    _frame().to_parquet(path, index=False)
    return path


def test_repair_table_only_fills_two_metadata_columns(tmp_path: Path) -> None:
    table = pq.read_table(_write_meta_file(tmp_path / "data"))

    repaired, changed, samples = script._repair_table(table, "AP", 3)

    assert changed == 4  # 4 行都至少缺一列
    assert repaired.column("symbol").to_pylist() == ["AP"] * 4
    assert repaired.column("interval_minutes").to_pylist() == [3.0] * 4
    # 已有非空值不得被覆盖
    assert samples  # 至少记录了缺失样本
    other = [
        column
        for column in table.column_names
        if column not in {"symbol", "interval_minutes"}
    ]
    assert repaired.select(other).equals(table.select(other))


def test_repair_casts_all_null_float_metadata_columns() -> None:
    """symbol 列被历史写成全 NaN float64 时也要恢复为 string/int64。"""
    table = pa.table(
        {
            "symbol": pa.array([None, None], type=pa.float64()),
            "interval_minutes": pa.array([float("nan"), float("nan")]),
            "close": pa.array([1.0, 2.0]),
        }
    )

    repaired, changed, _samples = script._repair_table(table, "AP", 3)

    assert changed == 2
    assert repaired.schema.field("symbol").type == pa.string()
    assert repaired.schema.field("interval_minutes").type == pa.int64()
    assert repaired.column("symbol").to_pylist() == ["AP", "AP"]
    assert repaired.column("interval_minutes").to_pylist() == [3, 3]
    assert repaired.column("close").to_pylist() == [1.0, 2.0]


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "data"
    path = _write_meta_file(root)
    before = path.read_bytes()

    code = script.main(
        [
            "--data-root",
            str(root),
            "--dry-run",
            "--report-json",
            str(tmp_path / "report.json"),
        ]
    )

    assert code == 0
    assert path.read_bytes() == before
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["summary"]["changed_rows"] == 4


def test_apply_fills_metadata_and_rollback_restores(tmp_path: Path) -> None:
    root = tmp_path / "data"
    path = _write_meta_file(root)
    before = pd.read_parquet(path)

    code = script.main(["--data-root", str(root), "--apply"])
    assert code == 0

    after = pd.read_parquet(path)
    assert list(after["symbol"]) == ["AP"] * 4
    assert list(after["interval_minutes"]) == [3.0] * 4
    for column in (
        "ts",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "open_interest",
        "series",
        "contract",
        "source",
    ):
        assert list(after[column]) == list(before[column])

    manifest = next((root / "backups" / "bar-metadata").glob("*/manifest.json"))
    assert script.main(["--rollback", str(manifest)]) == 0
    restored = pd.read_parquet(path)
    assert list(restored["symbol"].isna()) == list(before["symbol"].isna())
    assert list(restored["close"]) == list(before["close"])
