"""回测时间线 Parquet 读写：分页/筛选/字段 schema（B8-B）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.trading.infrastructure.backtest import timeline_store

TS = datetime(2026, 1, 5, 9, 15, tzinfo=UTC)
NAIVE_TS = datetime(2026, 1, 5, 9, 15)


def _events() -> list[dict[str, object]]:
    return [
        {
            "seq": 1,
            "event_type": "CONDITION_TRUE",
            "severity": "INFO",
            "ts": TS,
            "bar_close_ts": TS,
            "symbol": "rb",
            "rule_id": "s1",
            "timeframe": "15m",
            "machine_state": None,
            "phase": "armed",
            "intent_id": None,
            "intent_status": None,
            "payload": {"condition": "TRUE"},
            "payload_json": json.dumps({"condition": "TRUE"}),
            "reason": "demo",
        },
        {
            "seq": 2,
            "event_type": "INTENT_EXECUTED",
            "severity": "INFO",
            "ts": TS.replace(minute=16),
            "bar_close_ts": TS.replace(minute=16),
            "symbol": "rb",
            "rule_id": "s1",
            "timeframe": "1m",
            "machine_state": None,
            "phase": "holding",
            "intent_id": "intent-1",
            "intent_status": "EXECUTED",
            "payload": {"price": "3501"},
            "payload_json": json.dumps({"price": "3501"}),
            "reason": None,
        },
        {
            "seq": 3,
            "event_type": "CONDITION_TRUE",
            "severity": "WARNING",
            "ts": TS.replace(minute=30),
            "bar_close_ts": None,
            "symbol": "i",
            "rule_id": "s2",
            "timeframe": "15m",
            "machine_state": "ARMED",
            "phase": None,
            "intent_id": None,
            "intent_status": None,
            "payload": {},
            "payload_json": "{}",
            "reason": "i",
        },
    ]


@pytest.fixture
def timeline_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(timeline_store, "BACKTEST_ROOT", tmp_path)
    return tmp_path


def test_save_and_load_roundtrip(timeline_root: Path) -> None:
    del timeline_root
    path = timeline_store.save_timeline("bt-1", _events())
    assert path is not None and path.exists()
    loaded = timeline_store.load_timeline("bt-1")
    assert loaded["total"] == 3
    assert loaded["has_more"] is False
    first = loaded["items"][0]
    assert first["seq"] == 1
    assert first["event_type"] == "CONDITION_TRUE"
    assert first["payload"] == {"condition": "TRUE"}
    assert first["ts"] == TS.isoformat()
    assert loaded["items"][2]["symbol"] == "i"
    assert loaded["items"][2]["machine_state"] == "ARMED"


def test_filters_and_pagination(timeline_root: Path) -> None:
    del timeline_root
    timeline_store.save_timeline("bt-2", _events())
    filtered = timeline_store.load_timeline("bt-2", event_type="CONDITION_TRUE")
    assert filtered["total"] == 2
    assert [item["seq"] for item in filtered["items"]] == [1, 3]
    by_symbol = timeline_store.load_timeline("bt-2", symbol="i")
    assert [item["seq"] for item in by_symbol["items"]] == [3]
    by_rule = timeline_store.load_timeline("bt-2", rule_id="s1")
    assert by_rule["total"] == 2
    page = timeline_store.load_timeline("bt-2", offset=1, limit=1)
    assert page["total"] == 3
    assert page["has_more"] is True
    assert page["items"][0]["seq"] == 2


def test_missing_file_returns_empty(timeline_root: Path) -> None:
    del timeline_root
    assert timeline_store.load_timeline("bt-none") == {
        "items": [],
        "total": 0,
        "has_more": False,
    }


def test_empty_save_removes_stale_file(timeline_root: Path) -> None:
    del timeline_root
    path = timeline_store.save_timeline("bt-3", _events())
    assert path is not None
    assert timeline_store.save_timeline("bt-3", []) is None
    assert not path.exists()
    assert timeline_store.load_timeline("bt-3")["total"] == 0


def test_delete_timeline_cleans_query_result(timeline_root: Path) -> None:
    """回测重跑/失败清理：删除后查询必须为空，且删除幂等。"""
    del timeline_root
    path = timeline_store.save_timeline("bt-clean", _events())
    assert path is not None and path.exists()
    assert timeline_store.delete_timeline("bt-clean") is True
    assert not path.exists()
    assert timeline_store.load_timeline("bt-clean") == {
        "items": [],
        "total": 0,
        "has_more": False,
    }
    assert timeline_store.delete_timeline("bt-clean") is False


def test_naive_production_timestamps_roundtrip_as_shanghai(timeline_root: Path) -> None:
    """生产 runtime 的 naive 时间与 DB/equity 一致输出 +08:00。"""
    del timeline_root
    events = _events()
    events[0]["ts"] = NAIVE_TS
    events[0]["bar_close_ts"] = NAIVE_TS
    path = timeline_store.save_timeline("bt-naive", events)
    assert path is not None
    # Parquet 落盘即为 Asia/Shanghai（与 equity 写入前 _parse_ts 规范化一致）。
    frame = pd.read_parquet(path)
    assert str(frame["ts"].dt.tz) == "Asia/Shanghai"
    item = timeline_store.load_timeline("bt-naive")["items"][0]
    assert item["ts"] == "2026-01-05T09:15:00+08:00"
    assert item["bar_close_ts"] == "2026-01-05T09:15:00+08:00"
    # 与 DB 写入口径（_parse_ts 对 naive 按 Asia/Shanghai 解释）逐值一致。
    from futures_trading.trading.application.strategy.backtest.backtest_service import _parse_ts

    assert datetime.fromisoformat(item["ts"]) == _parse_ts(NAIVE_TS)
    assert datetime.fromisoformat(item["ts"]).utcoffset() == timedelta(hours=8)


def test_legacy_naive_parquet_is_read_as_shanghai(timeline_root: Path) -> None:
    """旧文件（写入前未本地化）读取时仍补 +08:00，不改变 aware 值。"""
    del timeline_root
    path = timeline_store.timeline_path("bt-legacy")
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "seq": 1,
                "ts": NAIVE_TS,
                "bar_close_ts": NAIVE_TS,
                "symbol": "rb",
                "rule_id": "s1",
                "timeframe": "15m",
                "event_type": "CONDITION_TRUE",
                "severity": "INFO",
                "machine_state": None,
                "phase": None,
                "intent_id": None,
                "intent_status": None,
                "reason": None,
                "payload_json": "{}",
            }
        ],
        columns=list(timeline_store.TIMELINE_COLUMNS),
    ).to_parquet(path, index=False)
    item = timeline_store.load_timeline("bt-legacy")["items"][0]
    assert item["ts"] == "2026-01-05T09:15:00+08:00"
    assert item["bar_close_ts"] == "2026-01-05T09:15:00+08:00"


def test_invalid_pagination_rejected(timeline_root: Path) -> None:
    del timeline_root
    with pytest.raises(ValidationError):
        timeline_store.load_timeline("bt-4", offset=-1)
    with pytest.raises(ValidationError):
        timeline_store.load_timeline("bt-4", limit=0)
