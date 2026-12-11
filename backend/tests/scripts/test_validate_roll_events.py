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


def test_merge_carries_previous_result_for_same_key() -> None:
    """同 key 事件沿用旧 verified/validation，重跑不降级（2026-12-11 修复）。"""
    event = dict(OLD_EVENT)
    event.pop("verified")
    event.pop("validation")
    previous = {
        "rb": [
            {
                **event,
                "verified": True,
                "validation": "ok_tq_daily",
                "validation_note": "price from TQ specific contract daily open",
            }
        ]
    }

    merged, missing, empty = script.merge_validated_events({"rb": [event]}, previous, {"rb"})

    assert missing == []
    assert empty == []
    assert merged["rb"][0]["verified"] is True
    assert merged["rb"][0]["validation"] == "ok_tq_daily"
    assert merged["rb"][0]["validation_note"] == (
        "price from TQ specific contract daily open"
    )


def test_merge_carries_previous_unverified_result_too() -> None:
    """旧未验证结果同样保留，不因本次重跑改变判定。"""
    event = dict(OLD_EVENT)
    event.pop("verified")
    event.pop("validation")
    previous = {"rb": [{**event, "verified": False, "validation": "price_mismatch"}]}

    merged, _, _ = script.merge_validated_events({"rb": [event]}, previous, {"rb"})

    assert merged["rb"][0]["verified"] is False
    assert merged["rb"][0]["validation"] == "price_mismatch"


def test_merge_does_not_carry_result_when_price_or_contract_changed() -> None:
    """价格/合约变更 = 新事件，不得沿用旧 verified，必须重新校验。"""
    previous = {"rb": [{**OLD_EVENT, "verified": True, "validation": "ok_tq_daily"}]}
    price_changed = {**OLD_EVENT, "new_price": "3101"}
    contract_changed = {**OLD_EVENT, "new_contract": "rb2602"}
    price_changed.pop("verified")
    contract_changed.pop("verified")

    merged, _, _ = script.merge_validated_events(
        {"rb": [price_changed, contract_changed]}, previous, {"rb"}
    )

    assert "verified" not in merged["rb"][0]
    assert "verified" not in merged["rb"][1]


def test_merge_marks_only_new_or_changed_events_for_validation() -> None:
    """"待校验"集合 = 缺 verified 的行；旧同 key 事件全部跳过（不整品种重跑）。"""
    carried = dict(OLD_EVENT)
    carried.pop("verified")
    carried.pop("validation")
    previous = {"rb": [{**carried, "verified": True, "validation": "ok_tq_daily"}]}

    merged, _, _ = script.merge_validated_events(
        {"rb": [carried, NEW_EVENT]}, previous, {"rb"}
    )
    pending = [event for event in merged["rb"] if "verified" not in event]

    assert pending == [NEW_EVENT]
