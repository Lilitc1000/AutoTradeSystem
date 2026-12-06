"""TQ 具体合约日线换月事件生成测试（纯函数，不触网）。

覆盖：TQ 日线日期归一、old/new 同日 open 选取、事件 ts 选择（jd 无夜盘 /
rb 有夜盘 / 沿用旧 ts）、缺失日线跳过、merge 保留旧事件、非目标品种保留、
日历不可用 fail-closed、安全写（备份/原子替换/审计/dry-run）、状态 JSON。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from futures_trading.common.trading_calendar import TradingCalendarError
from scripts.data import build_roll_events as script


def _daily_frame(rows: list[tuple[str, float]]) -> pd.DataFrame:
    """构造 TQ 日线：输入 (UTC ISO, open)，datetime 为 ns 纪元。"""
    return pd.DataFrame(
        {
            "datetime": [pd.Timestamp(ts, tz="UTC").value for ts, _ in rows],
            "open": [price for _, price in rows],
        }
    )


def test_normalize_daily_maps_utc_16_to_next_cst_trading_day() -> None:
    """TQ daily UTC 16:00（= CST 次日 00:00）归一到下一 CST 日。"""
    frame = _daily_frame(
        [
            ("2026-11-16 16:00", 3589.0),  # → 2026-11-17
            ("2026-11-17 16:00", float("nan")),  # 无效行忽略
            ("2026-11-18 16:00", 0.0),  # 非法价格忽略
            ("2026-11-19 16:00", 3850.0),  # → 2026-11-20
        ]
    )

    opens = script.normalize_daily_opens(frame)

    assert opens == {date(2026, 11, 17): 3589.0, date(2026, 11, 20): 3850.0}


def test_normalize_daily_empty_frame_is_empty() -> None:
    assert script.normalize_daily_opens(None) == {}
    assert script.normalize_daily_opens(pd.DataFrame()) == {}


def test_plan_rolls_only_emits_on_contract_change() -> None:
    mapping = {
        "2026-11-13": "jd2612",
        "2026-11-16": "jd2612",
        "2026-11-17": "jd2701",
        "2026-11-18": "jd2701",
        "2026-11-20": "jd2701",
    }

    plans = script.plan_rolls(mapping)

    assert plans == [script.RollPlan(date(2026, 11, 17), "jd2612", "jd2701")]


def test_select_ts_no_night_uses_roll_date_0900() -> None:
    plan = script.RollPlan(date(2026, 11, 17), "jd2612", "jd2701")

    ts = script.select_event_ts(plan, [], has_night=False)

    assert ts == "2026-11-17T09:00:00"


def test_select_ts_night_uses_previous_trading_day_2100() -> None:
    plan = script.RollPlan(date(2026, 11, 17), "rb2701", "rb2705")

    ts = script.select_event_ts(
        plan, [], has_night=True, prev_day_fn=lambda _day: date(2026, 11, 16)
    )

    assert ts == "2026-11-16T21:00:00"


def test_select_ts_cffex_uses_0930() -> None:
    """CFFEX 金融品种日盘 09:30 才可交易，事件锚点必须是 09:30。"""
    plan = script.RollPlan(date(2026, 11, 17), "IF2611", "IF2612")

    ts = script.select_event_ts(plan, [], has_night=False, cffex=True)

    assert ts == "2026-11-17T09:30:00"


def test_select_ts_cffex_reuses_old_0900_corrected_to_0930() -> None:
    """CFFEX 旧事件是商品口径 09:00 时，复用时纠正为 09:30。"""
    plan = script.RollPlan(date(2026, 11, 17), "IF2611", "IF2612")
    existing = [
        {
            "ts": "2026-11-17T09:00:00",
            "old_contract": "IF2611",
            "new_contract": "IF2612",
        }
    ]

    ts = script.select_event_ts(plan, existing, has_night=False, cffex=True)

    assert ts == "2026-11-17T09:30:00"


def test_select_ts_cffex_reuses_old_0925_corrected_to_0930() -> None:
    """CFFEX 集合竞价 09:25 不是可交易首根，复用旧 ts 时也纠正为 09:30。"""
    plan = script.RollPlan(date(2026, 11, 17), "T2611", "T2612")
    existing = [
        {
            "ts": "2026-11-17T09:25:00",
            "old_contract": "T2611",
            "new_contract": "T2612",
        }
    ]

    ts = script.select_event_ts(plan, existing, has_night=False, cffex=True)

    assert ts == "2026-11-17T09:30:00"


def test_select_ts_non_cffex_old_0900_unchanged() -> None:
    """非 CFFEX 无夜盘商品沿用旧 09:00，不被 CFFEX 纠正逻辑影响。"""
    plan = script.RollPlan(date(2026, 11, 17), "jd2612", "jd2701")
    existing = [
        {
            "ts": "2026-11-17T09:00:00",
            "old_contract": "jd2612",
            "new_contract": "jd2701",
        }
    ]

    ts = script.select_event_ts(plan, existing, has_night=False, cffex=False)

    assert ts == "2026-11-17T09:00:00"


def test_build_symbol_events_cffex_uses_0930_and_fixes_old_0900() -> None:
    """端到端：CFFEX 新事件落 09:30；同 pair 旧 09:00 事件被纠正。"""
    mapping = {"2026-11-14": "IF2612", "2026-11-17": "IF2701"}
    opens = {
        "IF2612": {date(2026, 11, 17): 3867.2},
        "IF2701": {date(2026, 11, 17): 3873.0},
    }

    rows, stats = script.build_symbol_events(
        "IF", mapping, [], lambda _symbol, contract: opens[contract]
    )

    assert rows[0]["ts"] == "2026-11-17T09:30:00"
    assert stats.generated == 1

    existing = [
        {
            "ts": "2026-11-17T09:00:00",
            "old_contract": "IF2612",
            "new_contract": "IF2701",
            "old_price": "1.0",
            "new_price": "2.0",
            "source": "tq_daily",
        }
    ]
    rows, stats = script.build_symbol_events(
        "IF2612", mapping, existing, lambda _symbol, contract: opens[contract]
    )

    assert rows[0]["ts"] == "2026-11-17T09:30:00"
    assert rows[0]["old_price"] == "3867.2"
    assert stats.generated == 1


def test_select_ts_reuses_existing_event_ts() -> None:
    """已有同 old/new 事件优先沿用旧 ts（同日/同交易日均可）。"""
    plan = script.RollPlan(date(2026, 11, 17), "jd2612", "jd2701")
    existing = [
        {
            "ts": "2026-11-17T09:00:00",
            "old_contract": "jd2612",
            "new_contract": "jd2701",
        }
    ]

    ts = script.select_event_ts(plan, existing, has_night=False)

    assert ts == "2026-11-17T09:00:00"


def test_select_ts_reuses_night_event_by_trading_day() -> None:
    """有夜盘旧事件 ts 日期为前一自然日，但交易日等于 roll date 时沿用。"""
    plan = script.RollPlan(date(2026, 11, 17), "rb2701", "rb2705")
    existing = [
        {
            "ts": "2026-11-16T21:00:00",
            "old_contract": "rb2701",
            "new_contract": "rb2705",
        }
    ]

    ts = script.select_event_ts(
        plan,
        existing,
        has_night=True,
        trading_day_of_fn=lambda _moment: date(2026, 11, 17),
    )

    assert ts == "2026-11-16T21:00:00"


def test_select_ts_same_pair_different_roll_date_not_reused() -> None:
    """同 (old,new) 的主向往返回切不能复用另一次换月的 ts。"""
    plan = script.RollPlan(date(2026, 2, 10), "RS607", "RS609")
    existing = [
        {
            "ts": "2026-01-30T09:00:00",
            "old_contract": "RS607",
            "new_contract": "RS609",
        }
    ]

    ts = script.select_event_ts(plan, existing, has_night=False)

    assert ts == "2026-02-10T09:00:00"


def test_build_symbol_events_skips_missing_daily_open() -> None:
    """old/new 任一缺该交易日日线 → 跳过事件并记录，不伪造价格。"""
    mapping = {"2026-11-13": "jd2612", "2026-11-17": "jd2701"}
    opens = {
        "jd2612": {date(2026, 11, 17): 3589.0},
        "jd2701": {},  # 新合约缺日线
    }

    rows, stats = script.build_symbol_events(
        "jd", mapping, [], lambda _symbol, contract: opens[contract]
    )

    assert rows == []
    assert stats.generated == 0
    assert len(stats.missing) == 1
    assert "jd2701" in stats.missing[0] and "缺日线" in stats.missing[0]


def test_build_symbol_events_uses_daily_open_and_jd_0900() -> None:
    mapping = {"2026-11-13": "jd2612", "2026-11-17": "jd2701"}
    opens = {
        "jd2612": {date(2026, 11, 17): 3589.0},
        "jd2701": {date(2026, 11, 17): 3216.0},
    }

    rows, stats = script.build_symbol_events(
        "jd", mapping, [], lambda _symbol, contract: opens[contract]
    )

    assert rows == [
        {
            "ts": "2026-11-17T09:00:00",
            "old_contract": "jd2612",
            "new_contract": "jd2701",
            "old_price": "3589.0",
            "new_price": "3216.0",
            "source": "tq_daily",
        }
    ]
    assert stats.generated == 1


def test_build_symbol_events_calendar_unavailable_is_fail_closed() -> None:
    """有夜盘品种日历不可用 → 跳过事件并记录，不猜日期。"""
    mapping = {"2026-11-13": "rb2701", "2026-11-17": "rb2705"}
    opens = {
        "rb2701": {date(2026, 11, 17): 3000.0},
        "rb2705": {date(2026, 11, 17): 3100.0},
    }

    def _raise(_day: date) -> date:
        raise TradingCalendarError("no calendar")

    rows, stats = script.build_symbol_events(
        "rb",
        mapping,
        [],
        lambda _symbol, contract: opens[contract],
        prev_day_fn=_raise,
    )

    assert rows == []
    assert stats.generated == 0
    assert len(stats.missing) == 1
    assert "日历不可用" in stats.missing[0]


def test_merge_updates_pair_and_preserves_unrecomputable_events() -> None:
    existing = [
        {
            "ts": "2025-01-15T09:00:00",
            "old_contract": "jd2502",
            "new_contract": "jd2505",
            "old_price": "3230.0",
            "new_price": "3311.0",
            "source": "l7_l8",
        },
        {
            "ts": "2026-11-17T09:00:00",
            "old_contract": "jd2612",
            "new_contract": "jd2701",
            "old_price": "1.0",
            "new_price": "2.0",
            "source": "l7_l8",
        },
    ]
    computed = [
        {
            "ts": "2026-11-17T09:00:00",
            "old_contract": "jd2612",
            "new_contract": "jd2701",
            "old_price": "3589.0",
            "new_price": "3216.0",
            "source": "tq_daily",
        }
    ]
    stats = script.SymbolStats()

    rows = script.merge_symbol_events(existing, computed, stats)

    assert len(rows) == 2
    assert rows[0]["old_contract"] == "jd2502"  # 无法重算的旧事件保留
    assert rows[1]["old_price"] == "3589.0"
    assert rows[1]["source"] == "tq_daily"
    assert stats.updated == 1
    assert stats.added == 0


def test_merge_appends_new_roll_event() -> None:
    existing = [
        {
            "ts": "2026-10-12T09:00:00",
            "old_contract": "jd2611",
            "new_contract": "jd2612",
            "old_price": "3675.0",
            "new_price": "3630.0",
            "source": "l7_l8",
        }
    ]
    computed = [
        {
            "ts": "2026-11-17T09:00:00",
            "old_contract": "jd2612",
            "new_contract": "jd2701",
            "old_price": "3589.0",
            "new_price": "3216.0",
            "source": "tq_daily",
        }
    ]
    stats = script.SymbolStats()

    rows = script.merge_symbol_events(existing, computed, stats)

    assert [row["new_contract"] for row in rows] == ["jd2612", "jd2701"]
    assert stats.added == 1


def test_merge_same_pair_different_ts_keeps_second_event() -> None:
    """同 (old,new) 不同 ts 的两条事件各自保留，不互相覆盖。"""
    existing = [
        {
            "ts": "2026-01-30T09:00:00",
            "old_contract": "RS607",
            "new_contract": "RS609",
            "old_price": "1.0",
            "new_price": "2.0",
            "source": "l7_l8",
        }
    ]
    computed = [
        {
            "ts": "2026-01-30T09:00:00",
            "old_contract": "RS607",
            "new_contract": "RS609",
            "old_price": "5453.0",
            "new_price": "5291.0",
            "source": "tq_daily",
        },
        {
            "ts": "2026-02-10T09:00:00",
            "old_contract": "RS607",
            "new_contract": "RS609",
            "old_price": "5840.0",
            "new_price": "5901.0",
            "source": "tq_daily",
        },
    ]
    stats = script.SymbolStats()

    rows = script.merge_symbol_events(existing, computed, stats)

    assert [row["ts"] for row in rows] == [
        "2026-01-30T09:00:00",
        "2026-02-10T09:00:00",
    ]
    assert rows[0]["old_price"] == "5453.0"
    assert rows[1]["old_price"] == "5840.0"
    assert stats.updated == 1
    assert stats.added == 1


def test_build_roll_events_preserves_other_symbols() -> None:
    mapping = {
        "jd": {"2026-11-13": "jd2612", "2026-11-17": "jd2701"},
        "rb": {"2026-11-13": "rb2701", "2026-11-17": "rb2705"},
    }
    existing = {
        "jd": [
            {
                "ts": "2026-10-12T09:00:00",
                "old_contract": "jd2611",
                "new_contract": "jd2612",
                "old_price": "3675.0",
                "new_price": "3630.0",
                "source": "l7_l8",
            }
        ],
        "rb": [
            {
                "ts": "2026-10-12T09:00:00",
                "old_contract": "rb2601",
                "new_contract": "rb2605",
                "old_price": "1.0",
                "new_price": "2.0",
                "source": "l7_l8",
            }
        ],
    }
    opens = {
        "jd2612": {date(2026, 11, 17): 3589.0},
        "jd2701": {date(2026, 11, 17): 3216.0},
    }

    result = script.build_roll_events(
        mapping, existing, ["jd"], lambda _symbol, contract: opens.get(contract, {})
    )

    assert result.events["rb"] == existing["rb"]  # 非目标品种原样保留
    assert len(result.events["jd"]) == 2
    assert result.stats["jd"].added == 1
    assert result.preserved_events == 2  # rb 1 条 + jd 旧事件未重算 1 条


def test_write_events_backs_up_and_writes_audit(tmp_path: Path) -> None:
    out = tmp_path / "roll_events_tq.json"
    out.write_text('{"old": []}', encoding="utf-8")
    backup_dir = tmp_path / "backups"

    backup = script.write_events(
        out,
        {"jd": [{"ts": "2026-11-17T09:00:00"}]},
        existing_path=tmp_path / "roll_events.json",
        stats={"jd": script.SymbolStats(generated=1)},
        totals={"generated": 1, "added": 1, "updated": 0, "unchanged": 0, "missing": 0},
        backup_dir=backup_dir,
        now=datetime(2026, 11, 28, 12, 0, 0),
    )

    assert backup is not None and backup.exists()
    assert json.loads(backup.read_text(encoding="utf-8")) == {"old": []}
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "jd": [{"ts": "2026-11-17T09:00:00"}]
    }
    audit = json.loads((backup_dir / script.AUDIT_NAME).read_text(encoding="utf-8"))
    assert audit["source"] == "tq_daily"
    assert audit["backup"] == str(backup)
    assert audit["sha256"]


def test_write_events_dry_run_does_not_touch_target(tmp_path: Path) -> None:
    out = tmp_path / "roll_events_tq.json"

    result = script.write_events(
        out,
        {"jd": []},
        existing_path=tmp_path / "roll_events.json",
        stats={},
        totals={"generated": 0, "added": 0, "updated": 0, "unchanged": 0, "missing": 0},
        backup_dir=tmp_path / "backups",
        dry_run=True,
    )

    assert result is None
    assert not out.exists()
    assert not (tmp_path / "backups").exists()


def test_plan_rolls_invalid_date_raises() -> None:
    with pytest.raises(ValueError, match="time data"):
        script.plan_rolls({"2026/11/17": "jd2701"})


def test_status_payload_reports_added_symbols_and_skipped() -> None:
    """refresh 需要的 added/updated/missing/added_symbols/changed_symbols/skipped 一次给全。"""
    result = script.BuildResult(
        events={"jd": [{"ts": "2026-11-17T09:00:00"}], "rb": []},
        stats={
            "jd": script.SymbolStats(generated=1, added=1),
            "rb": script.SymbolStats(generated=1, updated=1),
            "hc": script.SymbolStats(
                missing=["2026-11-17 hc2701->hc2705: 缺日线 old=有 new=无"]
            ),
        },
    )

    payload = script.status_payload(result, dry_run=True)

    assert payload["status"] == "DRY_RUN"
    assert payload["source"] == "tq_daily"
    assert payload["added"] == 1
    assert payload["updated"] == 1
    assert payload["missing"] == 1
    # 严格新增只含 jd；变更集合还要含价格被重算的 rb（必须重跑 validate）。
    assert payload["added_symbols"] == ["jd"]
    assert payload["changed_symbols"] == ["jd", "rb"]
    assert payload["events"] == 1
    assert payload["skipped"] == [
        "hc: 2026-11-17 hc2701->hc2705: 缺日线 old=有 new=无"
    ]
    assert payload["skipped_count"] == 1


def test_write_status_is_atomic_and_optional(tmp_path: Path) -> None:
    target = tmp_path / "status.json"
    script.write_status(str(target), {"status": "OK", "added": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "status": "OK",
        "added": 1,
    }
    # 空路径不写文件也不报错（手工跑脚本无需状态文件）。
    script.write_status("", {"status": "OK"})
