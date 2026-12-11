"""换月事件校验硬门禁回归（从 test_refresh_roll_data.py 拆出）。

覆盖旧历史 unverified 不重评、本次新增/变更事件 unverified 时恢复旧 validated。
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.scripts.test_refresh_roll_data import (
    _refresh,
    _validate_runner,
    _write_map,
)


def test_old_unverified_history_is_not_recounted(tmp_path: Path) -> None:
    """旧历史 unverified 不重评：本次只校验新增/变更事件。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    old_event = {
        "ts": "2026-01-01T09:00:00",
        "old_contract": "rb2601",
        "new_contract": "rb2605",
        "old_price": "3000",
        "new_price": "3100",
        "verified": False,
    }
    new_event = {
        "ts": "2026-11-05T09:00:00",
        "old_contract": "rb2605",
        "new_contract": "rb2609",
        "old_price": "3200",
        "new_price": "3300",
        "verified": True,
    }
    validated = tmp_path / "roll_events_validated.json"
    validated.write_text(json.dumps({"rb": [old_event]}), encoding="utf-8")
    runner, _calls = _validate_runner(
        validated,
        ok=True,
        payload=json.dumps({"rb": [old_event, new_event]}),
        build_status={
            "status": "OK",
            "added": 1,
            "added_symbols": ["rb"],
            "changed_symbols": ["rb"],
            "skipped": [],
        },
    )

    status = _refresh(map_path, runner)

    assert status["roll_validate"] == "OK"
    assert json.loads(validated.read_text(encoding="utf-8")) == {
        "rb": [old_event, new_event]
    }


def test_new_changed_event_unverified_restores_previous_validated(
    tmp_path: Path,
) -> None:
    """本次新增/变更事件 unverified 时才判 FAIL，并恢复旧 validated。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    old_event = {
        "ts": "2026-01-01T09:00:00",
        "old_contract": "rb2601",
        "new_contract": "rb2605",
        "old_price": "3000",
        "new_price": "3100",
        "verified": False,
    }
    new_event = {
        "ts": "2026-11-05T09:00:00",
        "old_contract": "rb2605",
        "new_contract": "rb2609",
        "old_price": "3200",
        "new_price": "3300",
        "verified": False,
    }
    validated = tmp_path / "roll_events_validated.json"
    previous = json.dumps({"rb": [old_event]})
    validated.write_text(previous, encoding="utf-8")
    runner, _calls = _validate_runner(
        validated,
        ok=True,
        payload=json.dumps({"rb": [old_event, new_event]}),
        build_status={
            "status": "OK",
            "added": 1,
            "added_symbols": ["rb"],
            "changed_symbols": ["rb"],
            "skipped": [],
        },
    )

    status = _refresh(map_path, runner)

    assert status["validate"] == "OK"
    assert status["roll_validate"] == "FAIL"
    assert validated.read_text(encoding="utf-8") == previous


