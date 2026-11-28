"""次主力历史映射的纯函数与安全写回测试。

覆盖：日线 UTC 16:00 → 下一 CST 交易日、单日次主力选择（排除 main / volume /
OI / 代码兜底 / 无候选跳过）、merge 不丢旧品种与日期、覆盖倒退拒绝、损坏旧文件
fail-closed。不触网：只用 fake frame / 纯函数，不调用真实 TQ。
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pandas as pd

from scripts.data import fetch_secondary_contract_map as script

OLD = {
    "jd": {"2026-11-17": "jd2612", "2026-11-19": "jd2702"},
    "rb": {"2026-11-19": "rb2701"},
}


def _bar(day: date, contract: str, volume: float, close_oi: float) -> script.DailyBar:
    return script.DailyBar(
        day=day, contract=contract, volume=volume, close_oi=close_oi
    )


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _load(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _backups(directory: Path) -> list[Path]:
    return [
        path
        for path in directory.glob("secondary_contract_history.*.json")
        if path.name != script.AUDIT_NAME
    ]


def test_normalize_daily_timestamp_utc16_to_next_cst_date() -> None:
    """TQ 日线 UTC 16:00 必须归一到下一 CST 交易日。"""
    raw = pd.Timestamp("2026-11-16 16:00:00", tz="UTC").value
    assert script.normalize_trading_date(raw) == date(2026, 11, 17)

    raw_next = pd.Timestamp("2026-11-17 16:00:00", tz="UTC").value
    assert script.normalize_trading_date(raw_next) == date(2026, 11, 18)


def test_normalize_invalid_or_padding_returns_none() -> None:
    assert script.normalize_trading_date(0) is None
    assert script.normalize_trading_date(None) is None
    assert script.normalize_trading_date(float("nan")) is None
    assert script.normalize_trading_date("not-a-timestamp") is None


def test_extract_daily_bars_filters_padding_and_uses_cst_date() -> None:
    """1970 padding 丢弃；有效行按 CST 交易日归一。"""
    raw = pd.Timestamp("2026-11-16 16:00:00", tz="UTC").value
    frame = pd.DataFrame(
        {
            "datetime": [raw, 0],
            "volume": [10.0, 5.0],
            "close_oi": [1.0, 2.0],
        }
    )

    bars = script.extract_daily_bars(frame, "jd2612")

    assert len(bars) == 1
    assert bars[0].day == date(2026, 11, 17)
    assert bars[0].contract == "jd2612"
    assert bars[0].volume == 10.0
    assert bars[0].close_oi == 1.0


def test_select_secondary_excludes_main_and_picks_max_volume() -> None:
    day = date(2026, 11, 17)
    bars = [
        _bar(day, "jd2701", 1000.0, 100.0),  # main 成交量最大也不能选
        _bar(day, "jd2612", 500.0, 80.0),
        _bar(day, "jd2702", 800.0, 60.0),
    ]

    assert script.select_secondary(bars, "jd2701") == "jd2702"


def test_select_secondary_breaks_volume_tie_by_close_oi() -> None:
    day = date(2026, 11, 19)
    bars = [
        _bar(day, "jd2612", 500.0, 10.0),
        _bar(day, "jd2702", 500.0, 20.0),
    ]

    assert script.select_secondary(bars, "jd2701") == "jd2702"


def test_select_secondary_breaks_full_tie_by_contract_code() -> None:
    day = date(2026, 11, 19)
    # 输入顺序故意倒置，验证按合约代码稳定排序而非依赖输入顺序。
    bars = [
        _bar(day, "jd2702", 500.0, 20.0),
        _bar(day, "jd2612", 500.0, 20.0),
    ]

    assert script.select_secondary(bars, "jd2701") == "jd2612"


def test_select_secondary_returns_none_without_eligible_candidates() -> None:
    day = date(2026, 11, 17)
    assert script.select_secondary([], "jd2701") is None
    assert script.select_secondary([_bar(day, "jd2701", 1000.0, 1.0)], "jd2701") is None
    assert script.select_secondary([_bar(day, "jd2612", 0.0, 50.0)], "jd2701") is None


def test_build_secondary_map_skips_day_without_main() -> None:
    day = date(2026, 11, 23)
    bars = {"jd2702": [_bar(day, "jd2702", 500.0, 20.0)]}

    assert script.build_secondary_map({}, bars) == {}


def test_build_secondary_map_skips_day_when_only_main_has_volume() -> None:
    day = date(2026, 11, 17)
    bars = {
        "jd2701": [_bar(day, "jd2701", 1000.0, 100.0)],
        "jd2612": [_bar(day, "jd2612", 0.0, 10.0)],
    }

    assert script.build_secondary_map({"2026-11-17": "jd2701"}, bars) == {}


def test_build_secondary_map_picks_each_day_excluding_main() -> None:
    bars = {
        "jd2701": [
            _bar(date(2026, 11, 17), "jd2701", 1000.0, 100.0),
            _bar(date(2026, 11, 19), "jd2701", 1000.0, 100.0),
        ],
        "jd2612": [
            _bar(date(2026, 11, 17), "jd2612", 500.0, 80.0),
            _bar(date(2026, 11, 19), "jd2612", 100.0, 30.0),
        ],
        "jd2702": [
            _bar(date(2026, 11, 17), "jd2702", 100.0, 20.0),
            _bar(date(2026, 11, 19), "jd2702", 500.0, 40.0),
        ],
    }
    main = {"2026-11-17": "jd2701", "2026-11-19": "jd2701"}

    assert script.build_secondary_map(main, bars) == {
        "2026-11-17": "jd2612",
        "2026-11-19": "jd2702",
    }


def test_merge_keeps_old_symbols_and_dates_missing_in_new() -> None:
    new = {"jd": {"2026-11-20": "jd2702"}}

    merged = script.merge_maps(OLD, new)

    assert merged["jd"]["2026-11-17"] == "jd2612"  # 新结果缺失的日期保留
    assert merged["jd"]["2026-11-19"] == "jd2702"
    assert merged["jd"]["2026-11-20"] == "jd2702"
    assert merged["rb"] == OLD["rb"]  # 本次未返回的品种完整保留
    assert script.latest_date(merged) == "2026-11-20"


def test_coverage_error_reports_lost_date() -> None:
    merged = {"jd": {"2026-11-19": "jd2702"}, "rb": OLD["rb"]}

    reason = script.coverage_error(OLD, merged)

    assert reason is not None
    assert "jd" in reason
    assert "2026-11-17" in reason


def test_coverage_error_reports_lost_symbol() -> None:
    merged = {"jd": OLD["jd"]}

    reason = script.coverage_error(OLD, merged)

    assert reason is not None
    assert "rb" in reason


def test_update_refuses_regressed_merge(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "secondary_contract_history.json"
    _write(path, OLD)
    before = path.read_bytes()

    def regress(_old: object, _new: object) -> dict[str, dict[str, str]]:
        return {"jd": {"2026-11-18": "jd2612"}}

    monkeypatch.setattr(script, "merge_maps", regress)

    rc = script.update_mapping(
        path, {"jd": {"2026-11-20": "jd2702"}}, backup_dir=tmp_path / "backups"
    )

    assert rc == 1
    assert path.read_bytes() == before


def test_corrupt_existing_mapping_is_not_overwritten(tmp_path: Path) -> None:
    """旧映射 JSON 损坏时 fail-closed，绝不能当空映射合并覆盖。"""
    path = tmp_path / "secondary_contract_history.json"
    path.write_text("{not json", encoding="utf-8")
    before = path.read_bytes()
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(
        path, {"jd": {"2026-11-20": "jd2702"}}, backup_dir=backup_dir
    )

    assert rc == 1
    assert path.read_bytes() == before
    assert not backup_dir.exists()


def test_structurally_invalid_mapping_is_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "secondary_contract_history.json"
    _write(path, {"jd": ["not", "a", "dict"]})
    before = path.read_bytes()

    rc = script.update_mapping(
        path,
        {"jd": {"2026-11-20": "jd2702"}, "rb": {"2026-11-20": "rb2701"}},
        backup_dir=tmp_path / "backups",
    )

    assert rc == 1
    assert path.read_bytes() == before


def test_all_failed_keeps_old_file_untouched_and_no_backup(tmp_path: Path) -> None:
    path = tmp_path / "secondary_contract_history.json"
    _write(path, OLD)
    before = path.read_bytes()
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(path, {}, failed=["jd", "rb"], backup_dir=backup_dir)

    assert rc == 1
    assert path.read_bytes() == before
    assert not backup_dir.exists()


def test_dry_run_does_not_write_or_backup(tmp_path: Path) -> None:
    path = tmp_path / "secondary_contract_history.json"
    _write(path, OLD)
    before = path.read_bytes()
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(
        path, {"jd": {"2026-11-20": "jd2702"}}, backup_dir=backup_dir, dry_run=True
    )

    assert rc == 0
    assert path.read_bytes() == before
    assert not backup_dir.exists()


def test_partial_failure_keeps_old_symbol_and_backs_up(tmp_path: Path) -> None:
    path = tmp_path / "secondary_contract_history.json"
    _write(path, OLD)
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(
        path,
        {"jd": {"2026-11-20": "jd2702"}},
        failed=["rb"],
        backup_dir=backup_dir,
    )

    assert rc == 0
    data = _load(path)
    assert data["rb"] == OLD["rb"]
    assert data["jd"]["2026-11-20"] == "jd2702"
    backups = _backups(backup_dir)
    assert len(backups) == 1
    assert _load(backups[0]) == OLD
    record = json.loads((backup_dir / script.AUDIT_NAME).read_text(encoding="utf-8"))
    assert record["status"] == "partial"
    assert record["failed_symbols"] == ["rb"]


def test_audit_records_symbols_latest_sha_and_backup(tmp_path: Path) -> None:
    path = tmp_path / "secondary_contract_history.json"
    _write(path, OLD)
    backup_dir = tmp_path / "backups"
    fetched = {
        "jd": {"2026-11-20": "jd2702"},
        "rb": {"2026-11-20": "rb2701"},
    }

    assert script.update_mapping(path, fetched, backup_dir=backup_dir) == 0

    record = json.loads((backup_dir / script.AUDIT_NAME).read_text(encoding="utf-8"))
    assert record["symbols"] == 2
    assert record["latest"] == "2026-11-20"
    assert record["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert Path(record["backup"]).exists()
    assert record["status"] == "ok"
    assert record["fetched_symbols"] == 2


def test_first_generation_writes_without_backup(tmp_path: Path) -> None:
    path = tmp_path / "secondary_contract_history.json"
    backup_dir = tmp_path / "backups"

    rc = script.update_mapping(
        path, {"jd": {"2026-11-20": "jd2702"}}, backup_dir=backup_dir
    )

    assert rc == 0
    assert _load(path) == {"jd": {"2026-11-20": "jd2702"}}
    assert _backups(backup_dir) == []
    record = json.loads((backup_dir / script.AUDIT_NAME).read_text(encoding="utf-8"))
    assert record["backup"] == ""


def test_atomic_write_json_actually_writes_and_leaves_no_tmp(tmp_path: Path) -> None:
    """实际写临时目录：非 dry-run 生成文件、内容正确、无 .tmp 残留。

    若 `os.replace(tmp, path)` 被重复执行，第二次会因 tmp 已不存在抛
    FileNotFoundError，本测试即失败。
    """
    path = tmp_path / "secondary_contract_history.json"
    payload = {"jd": {"2026-11-17": "jd2612"}}

    script._atomic_write_json(path, payload)

    assert path.exists()
    assert _load(path) == payload
    assert not path.with_suffix(path.suffix + ".tmp").exists()
