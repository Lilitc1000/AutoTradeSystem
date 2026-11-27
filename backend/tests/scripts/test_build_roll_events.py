"""换月事件 API 增量生成测试（F-94）。

覆盖：ExHq L7/L8 mock 生成、09:00 后首根（排除前夜盘）、已有事件原样保留、
API 缺失跳过不伪造、幂等合并、dry-run/备份/审计。不触网。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

from scripts.data import build_roll_events as script

MAPPING = {"rb": {"2026-11-03": "rb2601", "2026-11-05": "rb2605"}}


def _bars(rows: list[tuple[str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {"ts": pd.to_datetime([row[0] for row in rows]), "open": [row[1] for row in rows]}
    )


class FakeFetcher:
    """按 (symbol, suffix, day) 返回预设 DataFrame/None，并记录调用。"""

    def __init__(self, data: dict[tuple[str, str, str], pd.DataFrame | None]) -> None:
        self.data = data
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, symbol: str, suffix: str, day: str) -> pd.DataFrame | None:
        self.calls.append((symbol, suffix, day))
        return self.data.get((symbol, suffix, day))


def test_api_source_takes_night_first_bar_on_roll_day() -> None:
    """B-8：锚点 = 换月交易日首根 bar（有夜盘 = 前一自然日 21:00）。"""
    fetcher = FakeFetcher(
        {
            ("rb", "L7", "2026-11-05"): _bars(
                [
                    ("2026-11-04 21:00", 3000.0),  # 前一晚夜盘首根：即换月交易日首根
                    ("2026-11-04 21:01", 3001.0),
                    ("2026-11-05 09:00", 3020.0),  # 日盘首根晚于夜盘，不是锚
                ]
            ),
            ("rb", "L8", "2026-11-05"): _bars(
                [("2026-11-04 21:00", 3100.0), ("2026-11-05 09:00", 3120.0)]
            ),
        }
    )

    events, skipped = script._api_events(MAPPING, {}, ["rb"], fetcher)

    assert skipped == []
    assert events == {
        "rb": [
            {
                "ts": "2026-11-04T21:00:00",
                "old_contract": "rb2601",
                "new_contract": "rb2605",
                "old_price": "3000.0",
                "new_price": "3100.0",
                "source": "l7_l8",
            }
        ]
    }
    # 第一次出现的合约不是换月，不应拉取
    assert fetcher.calls == [("rb", "L7", "2026-11-05"), ("rb", "L8", "2026-11-05")]


def test_existing_events_preserved_and_only_missing_day_fetched() -> None:
    existing = {
        "rb": [
            {
                "ts": "2026-11-05T09:00:00",
                "old_contract": "rb2601",
                "new_contract": "rb2605",
                "old_price": "111.0",
                "new_price": "222.0",
                "source": "l7_l8",
            }
        ]
    }
    mapping = {"rb": {"2026-11-05": "rb2605", "2026-11-06": "rb2701"}}
    fetcher = FakeFetcher(
        {
            ("rb", "L7", "2026-11-06"): _bars([("2026-11-06 09:00", 4000.0)]),
            ("rb", "L8", "2026-11-06"): _bars([("2026-11-06 09:00", 4100.0)]),
        }
    )

    new_events, skipped = script._api_events(mapping, existing, ["rb"], fetcher)
    merged, added = script.merge_events(existing, new_events)

    assert skipped == []
    assert fetcher.calls == [("rb", "L7", "2026-11-06"), ("rb", "L8", "2026-11-06")]
    assert added == 1
    assert merged["rb"][0]["old_price"] == "111.0"  # 已有事件原样保留
    assert merged["rb"][0]["new_price"] == "222.0"
    assert merged["rb"][1]["ts"] == "2026-11-06T09:00:00"


def test_api_missing_is_skipped_without_fabricating() -> None:
    fetcher = FakeFetcher({("rb", "L7", "2026-11-05"): None})
    existing = {"rb": [{"ts": "2026-10-01T09:00:00", "old_price": "1", "new_price": "2"}]}

    new_events, skipped = script._api_events(MAPPING, existing, ["rb"], fetcher)
    merged, added = script.merge_events(existing, new_events)

    assert new_events == {}
    assert added == 0
    assert len(skipped) == 1
    assert "rb 2026-11-05" in skipped[0]
    assert merged == existing


def test_fetcher_exception_is_recorded_as_skip() -> None:
    def boom(_symbol: str, _suffix: str, _day: str) -> None:
        raise TimeoutError("ExHq 超时")

    new_events, skipped = script._api_events(MAPPING, {}, ["rb"], boom)

    assert new_events == {}
    assert "TimeoutError" in skipped[0] or "超时" in skipped[0]


def test_mismatched_first_bar_times_are_skipped() -> None:
    fetcher = FakeFetcher(
        {
            ("rb", "L7", "2026-11-05"): _bars([("2026-11-05 09:00", 3000.0)]),
            ("rb", "L8", "2026-11-05"): _bars([("2026-11-05 09:01", 3100.0)]),
        }
    )

    new_events, skipped = script._api_events(MAPPING, {}, ["rb"], fetcher)

    assert new_events == {}
    assert "时间不一致" in skipped[0]


def test_merge_events_is_idempotent() -> None:
    new = {
        "rb": [
            {
                "ts": "2026-11-05T09:00:00",
                "old_contract": "rb2601",
                "new_contract": "rb2605",
                "old_price": "3000.0",
                "new_price": "3100.0",
                "source": "l7_l8",
            }
        ]
    }

    once, added_once = script.merge_events({}, new)
    twice, added_twice = script.merge_events(once, new)

    assert added_once == 1
    assert added_twice == 0
    assert twice == once


def test_first_open_takes_window_first_bar() -> None:
    """B-8：fetch_one 已按交易日裁剪窗口，首根 = 夜盘 21:00（前一自然日）。"""
    df = _bars([("2026-11-04 21:00", 3000.0), ("2026-11-05 09:00", 3010.0)])

    assert script._first_open(df) == ("2026-11-04T21:00:00", 3000.0)


def test_first_open_falls_back_to_day_session_without_night() -> None:
    """无夜盘品种：窗口首根 = 当日日盘 09:00。"""
    df = _bars([("2026-11-05 09:00", 3000.0)])

    assert script._first_open(df) == ("2026-11-05T09:00:00", 3000.0)


def test_dry_run_does_not_write_or_backup(tmp_path: Path) -> None:
    out = tmp_path / "roll_events.json"
    backup_dir = tmp_path / "backups"

    backup = script.write_events(
        out,
        {"rb": [{"ts": "2026-11-05T09:00:00"}]},
        source=script.SOURCE_API,
        added=1,
        skipped=[],
        backup_dir=backup_dir,
        dry_run=True,
    )

    assert backup is None
    assert not out.exists()
    assert not backup_dir.exists()


def test_write_events_backs_up_and_records_audit(tmp_path: Path) -> None:
    out = tmp_path / "roll_events.json"
    out.write_text('{"rb": [{"ts": "2026-11-01T09:00:00"}]}', encoding="utf-8")
    backup_dir = tmp_path / "backups"
    events = {
        "rb": [
            {"ts": "2026-11-01T09:00:00"},
            {"ts": "2026-11-05T09:00:00"},
        ]
    }

    backup = script.write_events(
        out,
        events,
        source=script.SOURCE_API,
        added=1,
        skipped=["cu 2026-11-05: API 缺 L7/L8 09:00 后首根"],
        backup_dir=backup_dir,
    )

    assert backup is not None
    assert json.loads(backup.read_text(encoding="utf-8")) == {
        "rb": [{"ts": "2026-11-01T09:00:00"}]
    }
    assert json.loads(out.read_text(encoding="utf-8")) == events
    record = json.loads((backup_dir / script.AUDIT_NAME).read_text(encoding="utf-8"))
    assert record["source"] == script.SOURCE_API
    assert record["events"] == 2
    assert record["added"] == 1
    assert record["skipped"] == ["cu 2026-11-05: API 缺 L7/L8 09:00 后首根"]
    assert len(record["sha256"]) == 64


def test_tdx_empty_result_keeps_existing_file(
    monkeypatch, tmp_path: Path
) -> None:
    """TDX 源整批失败（如 /mnt/d 未挂载）时不得把已有事件清空。"""
    mapping_path = tmp_path / "map.json"
    mapping_path.write_text(json.dumps(MAPPING), encoding="utf-8")
    out = tmp_path / "roll_events.json"
    out.write_text('{"rb": [{"ts": "2026-11-01T09:00:00"}]}', encoding="utf-8")
    before = out.read_bytes()

    monkeypatch.setattr(script, "_tdx_events", lambda _src, _symbol, _mapping: ([], "缺 L7/L8"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_roll_events.py",
            "--map",
            str(mapping_path),
            "--out",
            str(out),
            "--backup-dir",
            str(tmp_path / "backups"),
        ],
    )

    assert script.main() == 1
    assert out.read_bytes() == before


def test_tdx_partial_missing_keeps_existing_events_for_other_symbols(
    monkeypatch, tmp_path: Path
) -> None:
    """复审严重 2：TDX 分支部分品种缺 L7/L8 时不得整文件覆盖删除其他品种事件。"""
    mapping_path = tmp_path / "map.json"
    mapping_path.write_text(
        json.dumps(
            {
                "rb": {"2026-11-05": "rb2605"},
                "hc": {"2026-11-05": "hc2605"},
                "cu": {"2026-11-05": "cu2605"},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "roll_events.json"
    existing = {
        "rb": [{"ts": "2026-10-01T09:00:00", "old_contract": "rb2610"}],
        "hc": [{"ts": "2026-10-02T09:00:00", "old_contract": "hc2610"}],
        "cu": [{"ts": "2026-10-03T09:00:00", "old_contract": "cu2610"}],
    }
    out.write_text(json.dumps(existing), encoding="utf-8")
    new_rb = {"ts": "2026-11-05T09:00:00", "old_contract": "rb2601", "new_contract": "rb2605"}

    def fake_tdx(_src: Path, symbol: str, _mapping: object) -> tuple[list[dict[str, object]], str]:
        if symbol == "rb":
            return [new_rb], ""
        return [], "缺 L7/L8"

    monkeypatch.setattr(script, "_tdx_events", fake_tdx)
    status_path = tmp_path / "build-status.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_roll_events.py",
            "--map",
            str(mapping_path),
            "--out",
            str(out),
            "--backup-dir",
            str(tmp_path / "backups"),
            "--status-json",
            str(status_path),
        ],
    )

    assert script.main() == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert [row["ts"] for row in data["rb"]] == [
        "2026-10-01T09:00:00",
        "2026-11-05T09:00:00",
    ]
    assert data["hc"] == existing["hc"]
    assert data["cu"] == existing["cu"]
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["status"] == "OK"
    assert sorted(status["skipped"]) == ["cu: 缺 L7/L8", "hc: 缺 L7/L8"]
    assert status["skipped_count"] == 2
    # 只有 rb 真正新增了事件，refresh 只需校验 rb（F-94 防全量超时）
    assert status["added_symbols"] == ["rb"]


def test_status_added_symbols_excludes_existing_event_days(monkeypatch, tmp_path: Path) -> None:
    """同品种重复日期不算新增：added_symbols 只含真正新增事件的品种。"""
    mapping_path = tmp_path / "map.json"
    mapping_path.write_text(
        json.dumps({"rb": {"2026-11-05": "rb2605"}, "hc": {"2026-11-05": "hc2605"}}),
        encoding="utf-8",
    )
    out = tmp_path / "roll_events.json"
    existing = {
        "rb": [{"ts": "2026-10-01T09:00:00", "old_contract": "rb2610"}],
        "hc": [{"ts": "2026-11-05T09:00:00", "old_contract": "hc2601"}],
    }
    out.write_text(json.dumps(existing), encoding="utf-8")
    new_rb = {"ts": "2026-11-05T09:00:00", "old_contract": "rb2601", "new_contract": "rb2605"}
    new_hc = {"ts": "2026-11-05T09:00:00", "old_contract": "hc2601", "new_contract": "hc2605"}

    def fake_tdx(_src: Path, symbol: str, _mapping: object) -> tuple[list[dict[str, object]], str]:
        return ([new_rb] if symbol == "rb" else [new_hc]), ""

    monkeypatch.setattr(script, "_tdx_events", fake_tdx)
    status_path = tmp_path / "build-status.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_roll_events.py",
            "--map",
            str(mapping_path),
            "--out",
            str(out),
            "--backup-dir",
            str(tmp_path / "backups"),
            "--status-json",
            str(status_path),
        ],
    )

    assert script.main() == 0
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["added"] == 1
    assert status["added_symbols"] == ["rb"]
    assert status["events"] == 3

    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["hc"] == existing["hc"]


def test_relabel_kept_old_anchor_notes_rewrites_only_unshifted(tmp_path: Path) -> None:
    """B-8 评审 P1：未移锚事件 note 改 kept_old_anchor:<原因>，已移锚不动。"""
    pre_b8 = tmp_path / "pre-b8.json"
    validated = tmp_path / "validated.json"
    pre_b8.write_text(
        json.dumps(
            {
                "CY": [{"ts": "2025-08-04T09:00:00", "old_contract": "CY509", "new_contract": "CY511"}],
                "rb": [{"ts": "2025-04-07T09:00:00", "old_contract": "rb2510", "new_contract": "rb2605"}],
            }
        ),
        encoding="utf-8",
    )
    validated.write_text(
        json.dumps(
            {
                "CY": [
                    {
                        "ts": "2025-08-04T09:00:00",
                        "old_contract": "CY509",
                        "new_contract": "CY511",
                        "validation_note": "b8 anchor shifted (night-first bar)",
                    }
                ],
                "rb": [
                    {
                        "ts": "2025-04-06T21:00:00",
                        "old_contract": "rb2510",
                        "new_contract": "rb2605",
                        "validation_note": "b8 anchor shifted (night-first bar)",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    relabeled = script.relabel_kept_old_anchor_notes(validated, pre_b8)

    assert relabeled == 1
    data = json.loads(validated.read_text(encoding="utf-8"))
    assert data["CY"][0]["validation_note"] == (
        "kept_old_anchor:l7_l8_section_missing; not shifted in b8"
    )
    # rb ts 已移锚（与 pre-b8 不同）：note 原样保留，其余字段不动
    assert data["rb"][0]["validation_note"] == "b8 anchor shifted (night-first bar)"
    assert data["rb"][0]["ts"] == "2025-04-06T21:00:00"

    # 幂等：重跑不再改动
    assert script.relabel_kept_old_anchor_notes(validated, pre_b8) == 0


def test_relabel_kept_old_anchor_notes_post_export_mapping(tmp_path: Path) -> None:
    """晚于导出日的未移锚事件归因 mapping_later_than_export。"""
    pre_b8 = tmp_path / "pre-b8.json"
    validated = tmp_path / "validated.json"
    row = {"ts": "2026-11-13T09:00:00", "old_contract": "PK612", "new_contract": "PK703"}
    pre_b8.write_text(json.dumps({"PK": [row]}), encoding="utf-8")
    validated.write_text(
        json.dumps({"PK": [dict(row, validation_note="b8 anchor shifted")]}),
        encoding="utf-8",
    )

    assert script.relabel_kept_old_anchor_notes(validated, pre_b8) == 1
    data = json.loads(validated.read_text(encoding="utf-8"))
    assert data["PK"][0]["validation_note"] == (
        "kept_old_anchor:mapping_later_than_export_2026-11-09; not shifted in b8"
    )
