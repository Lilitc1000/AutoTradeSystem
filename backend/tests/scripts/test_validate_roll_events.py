"""换月事件校验的加载/合并语义测试（F-94）。

- 自动刷新走 `--merge-validated`：只替换本次新增品种，其他品种原样保留，
  新增事件进入 validated（全量 `--no-resume` 在真实数据上会超时）。
- `--no-resume` 全量模式保留为手工兜底。
本文件只测纯加载/合并逻辑，不触网、不实例化 tqsdk。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.data import validate_roll_events as script

OLD_EVENT = {
    "ts": "2026-10-01T09:00:00",
    "old_contract": "rb2610",
    "new_contract": "rb2601",
    "old_price": "3000",
    "new_price": "3100",
    "source": "l7_l8",
    "verified": True,
    "validation": "ok",
}
NEW_EVENT = {
    "ts": "2026-11-05T09:00:00",
    "old_contract": "rb2601",
    "new_contract": "rb2605",
    "old_price": "3200",
    "new_price": "3300",
    "source": "l7_l8",
}


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_no_resume_keeps_new_events_not_overwritten_by_old_validated(tmp_path: Path) -> None:
    events = tmp_path / "roll_events.json"
    validated = tmp_path / "roll_events_validated.json"
    _write(events, {"rb": [OLD_EVENT, NEW_EVENT]})
    _write(validated, {"rb": [OLD_EVENT]})

    raw = script.load_events_for_validation(events, validated, None, no_resume=True)

    assert raw == {"rb": [OLD_EVENT, NEW_EVENT]}


def test_resume_replaces_symbol_with_old_validated_rows(tmp_path: Path) -> None:
    """记录 resume 的既有语义：真跑自动刷新会丢新增事件，所以必须禁用。"""
    events = tmp_path / "roll_events.json"
    validated = tmp_path / "roll_events_validated.json"
    _write(events, {"rb": [OLD_EVENT, NEW_EVENT]})
    _write(validated, {"rb": [OLD_EVENT]})

    raw = script.load_events_for_validation(events, validated, None, no_resume=False)

    assert raw == {"rb": [OLD_EVENT]}


def test_resume_keeps_targeted_symbol_from_events(tmp_path: Path) -> None:
    """分批校验：点名的品种重新读 roll_events（含新增），未点名品种继承旧结果。"""
    events = tmp_path / "roll_events.json"
    validated = tmp_path / "roll_events_validated.json"
    _write(events, {"rb": [OLD_EVENT, NEW_EVENT], "hc": [{"ts": "2026-11-01T09:00:00"}]})
    _write(
        validated,
        {
            "rb": [OLD_EVENT],
            "hc": [{"ts": "2026-10-01T09:00:00", "verified": True}],
        },
    )

    raw = script.load_events_for_validation(events, validated, {"rb"}, no_resume=False)

    assert raw["rb"] == [OLD_EVENT, NEW_EVENT]
    assert raw["hc"] == [{"ts": "2026-10-01T09:00:00", "verified": True}]


def test_corrupt_validated_falls_back_to_events(tmp_path: Path) -> None:
    events = tmp_path / "roll_events.json"
    validated = tmp_path / "roll_events_validated.json"
    _write(events, {"rb": [NEW_EVENT]})
    validated.write_text("{not json", encoding="utf-8")

    raw = script.load_events_for_validation(events, validated, None, no_resume=False)

    assert raw == {"rb": [NEW_EVENT]}


def test_invalid_events_structure_raises(tmp_path: Path) -> None:
    events = tmp_path / "roll_events.json"
    validated = tmp_path / "roll_events_validated.json"
    _write(events, ["not", "a", "dict"])

    with pytest.raises(ValueError, match="不是"):
        script.load_events_for_validation(events, validated, None, no_resume=False)


def test_merge_validated_replaces_only_wanted_and_adds_new_event() -> None:
    """合并模式：指定品种用 roll_events 全量行替换（含新事件），其他品种原样。"""
    events = {"rb": [OLD_EVENT, NEW_EVENT], "hc": [{"ts": "2026-11-02T09:00:00"}]}
    previous = {
        "rb": [OLD_EVENT],
        "hc": [{"ts": "2026-10-02T09:00:00", "verified": True, "validation": "ok"}],
        "cu": [{"ts": "2026-10-03T09:00:00", "verified": True, "validation": "ok"}],
    }

    merged, missing, empty = script.merge_validated_events(events, previous, {"rb"})

    assert merged["rb"] == [OLD_EVENT, NEW_EVENT]
    assert merged["hc"] == previous["hc"]
    assert merged["cu"] == previous["cu"]
    assert missing == []
    assert empty == []


def test_merge_validated_missing_symbol_keeps_old_rows_marked() -> None:
    """指定品种在 roll_events 中不存在：保留旧行并明确标 not_in_roll_events。"""
    events = {"rb": [NEW_EVENT]}
    previous = {
        "rb": [OLD_EVENT],
        "hc": [{"ts": "2026-10-02T09:00:00", "verified": True, "validation": "ok"}],
    }

    merged, missing, empty = script.merge_validated_events(events, previous, {"hc", "cu"})

    assert merged["rb"] == [OLD_EVENT]  # 未点名品种原样保留，不被 roll_events 覆盖
    assert missing == ["cu", "hc"]
    assert empty == []
    # 缺失品种的旧行保留，但显式失效，回测计入 unverified
    assert merged["hc"] == [{"ts": "2026-10-02T09:00:00", "verified": False, "validation": "not_in_roll_events"}]
    assert "cu" not in merged  # 旧 validated 中没有该品种时不凭空造空行


def test_merge_validated_empty_symbol_marks_old_rows() -> None:
    """指定品种在 roll_events 中为空：同样保留旧行并标 not_in_roll_events。"""
    previous = {"rb": [dict(OLD_EVENT)]}

    merged, missing, empty = script.merge_validated_events({"rb": []}, previous, {"rb"})

    assert missing == []
    assert empty == ["rb"]
    assert merged["rb"][0]["verified"] is False
    assert merged["rb"][0]["validation"] == "not_in_roll_events"


def test_merge_validated_never_drops_other_symbols_without_old_file() -> None:
    """旧 validated 不存在时只写本次品种，不影响后续合并（首次生成）。"""
    merged, missing, empty = script.merge_validated_events({"rb": [NEW_EVENT]}, {}, {"rb"})

    assert merged == {"rb": [NEW_EVENT]}
    assert missing == []
    assert empty == []
