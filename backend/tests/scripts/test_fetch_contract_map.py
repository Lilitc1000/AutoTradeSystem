"""主力映射增量合并安全测试（F-94）。

覆盖：旧品种/日期保留、部分失败不清空、覆盖不倒退拒绝替换、备份/审计/dry-run。
不触网：只测纯合并/写入函数，tqsdk 拉取不在本文件范围。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scripts.data import fetch_contract_map as script

OLD = {
    "rb": {"2026-11-01": "rb2601", "2026-11-03": "rb2605"},
    "hc": {"2026-11-03": "hc2605"},
}


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _load(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _backups(directory: Path) -> list[Path]:
    return [path for path in directory.glob("main_contract_history.*.json") if path.name != script.AUDIT_NAME]


def test_merge_keeps_old_symbols_and_dates_missing_in_new() -> None:
    new = {
        "rb": {"2026-11-03": "rb2605", "2026-11-04": "rb2605"},
        "cu": {"2026-11-04": "cu2601"},
    }

    merged = script.merge_maps(OLD, new)

    assert merged["rb"]["2026-11-01"] == "rb2601"  # 新结果缺失的日期保留
    assert merged["rb"]["2026-11-04"] == "rb2605"  # 新日期追加
    assert merged["hc"] == OLD["hc"]  # 本次未返回的品种完整保留
    assert merged["cu"] == {"2026-11-04": "cu2601"}
    assert script.latest_date(merged) == "2026-11-04"


def test_partial_failure_keeps_old_mapping_and_backs_up(tmp_path: Path) -> None:
    path = tmp_path / "main_contract_history.json"
    _write(path, OLD)
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(
        path,
        {"rb": {"2026-11-04": "rb2605"}},
        failed=["hc"],
        backup_dir=backup_dir,
    )

    assert rc == 0
    data = _load(path)
    assert data["hc"] == OLD["hc"]
    assert data["rb"]["2026-11-04"] == "rb2605"
    backups = _backups(backup_dir)
    assert len(backups) == 1
    assert _load(backups[0]) == OLD


def test_all_failed_keeps_old_file_untouched_and_no_backup(tmp_path: Path) -> None:
    path = tmp_path / "main_contract_history.json"
    _write(path, OLD)
    before = path.read_bytes()
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(path, {}, failed=["rb", "hc"], backup_dir=backup_dir)

    assert rc == 1
    assert path.read_bytes() == before
    assert not backup_dir.exists()


def test_coverage_error_reports_lost_symbol() -> None:
    reason = script.coverage_error(OLD, {"rb": OLD["rb"]})

    assert reason is not None
    assert "hc" in reason


def test_coverage_error_reports_date_regression() -> None:
    merged = {"rb": {"2026-11-01": "rb2601"}, "hc": OLD["hc"]}

    reason = script.coverage_error(OLD, merged)

    assert reason is not None
    assert "倒退" in reason


def test_update_refuses_regressed_merge(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "main_contract_history.json"
    _write(path, OLD)
    before = path.read_bytes()

    def regress(_old: object, _new: object) -> dict[str, dict[str, str]]:
        return {"rb": {"2026-10-31": "rb2610"}}

    monkeypatch.setattr(script, "merge_maps", regress)

    rc = script.update_mapping(path, {"rb": {"2026-11-04": "rb2605"}}, backup_dir=tmp_path / "b")

    assert rc == 1
    assert path.read_bytes() == before


def test_audit_records_symbols_latest_sha_and_backup(tmp_path: Path) -> None:
    path = tmp_path / "main_contract_history.json"
    _write(path, OLD)
    backup_dir = tmp_path / "backups"

    assert (
        script.update_mapping(
            path,
            {"rb": {"2026-11-04": "rb2605"}, "cu": {"2026-11-04": "cu2601"}},
            backup_dir=backup_dir,
        )
        == 0
    )

    record = json.loads((backup_dir / script.AUDIT_NAME).read_text(encoding="utf-8"))
    assert record["symbols"] == 3
    assert record["latest"] == "2026-11-04"
    assert record["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert Path(record["backup"]).exists()
    assert record["status"] == "ok"


def test_dry_run_does_not_write_or_backup(tmp_path: Path) -> None:
    path = tmp_path / "main_contract_history.json"
    _write(path, OLD)
    before = path.read_bytes()
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(path, {"rb": {"2026-11-04": "rb2605"}}, backup_dir=backup_dir, dry_run=True)

    assert rc == 0
    assert path.read_bytes() == before
    assert not backup_dir.exists()


def test_first_generation_writes_without_backup(tmp_path: Path) -> None:
    path = tmp_path / "main_contract_history.json"
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(path, {"rb": {"2026-11-04": "rb2605"}}, backup_dir=backup_dir)

    assert rc == 0
    assert _load(path) == {"rb": {"2026-11-04": "rb2605"}}
    assert _backups(backup_dir) == []
    record = json.loads((backup_dir / script.AUDIT_NAME).read_text(encoding="utf-8"))
    assert record["backup"] == ""


def test_corrupt_existing_mapping_is_not_overwritten(tmp_path: Path) -> None:
    """旧映射 JSON 损坏时 fail-closed，绝不能当空映射合并覆盖。"""
    path = tmp_path / "main_contract_history.json"
    path.write_text("{not json", encoding="utf-8")
    before = path.read_bytes()
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(path, {"rb": {"2026-11-04": "rb2605"}}, backup_dir=backup_dir)

    assert rc == 1
    assert path.read_bytes() == before
    assert not backup_dir.exists()


def test_structurally_invalid_mapping_is_not_overwritten(tmp_path: Path) -> None:
    """结构异常（品种值不是对象）同样保留旧文件。"""
    path = tmp_path / "main_contract_history.json"
    _write(path, {"rb": ["not", "a", "dict"]})
    before = path.read_bytes()

    rc = script.update_mapping(
        path,
        {"rb": {"2026-11-04": "rb2605"}, "cu": {"2026-11-04": "cu2601"}},
        backup_dir=tmp_path / "backups",
    )

    assert rc == 1
    assert path.read_bytes() == before


def test_default_history_window_covers_earlier_rolls() -> None:
    """默认取数窗口必须覆盖 2023-07 之前；旧默认 800 曾截断 2022-12 起的换月。"""
    assert script.DEFAULT_DAYS == script.DEFAULT_HISTORY_DAYS == 1500
