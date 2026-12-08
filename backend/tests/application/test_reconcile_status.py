"""对账可观测性分类/元数据/payload 单测（不依赖 DB/Redis）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import OperationalError, ProgrammingError

from futures_trading.common.errors import ValidationError
from futures_trading.trading.application.execution.reconcile_status import (
    ReconcileFailureClass,
    ReconcileStatusTracker,
    SchemaMismatchError,
    build_reconcile_payload,
    classify_reconcile_error,
    classify_reconcile_outcome,
    coerce_failure_class,
    report_checked_at,
    retry_delay,
)


def test_classify_none_is_none_class() -> None:
    assert classify_reconcile_error(None) is ReconcileFailureClass.NONE


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("柜台查询超时"),
        RuntimeError("query_order ErrorID=7 查询权限不足"),
        RuntimeError("CTP 会话未就绪"),
        ConnectionError("connection reset by peer"),
    ],
)
def test_query_and_session_errors_are_query_unavailable(exc: BaseException) -> None:
    """查询/会话异常 → QUERY_UNAVAILABLE，绝不当柜台无数据。"""
    assert classify_reconcile_error(exc) is ReconcileFailureClass.QUERY_UNAVAILABLE


def test_local_db_error_is_classified() -> None:
    exc = OperationalError("SELECT 1", {}, Exception("connection refused"))
    assert classify_reconcile_error(exc) is ReconcileFailureClass.LOCAL_DB


def test_redis_error_is_classified() -> None:
    assert (
        classify_reconcile_error(RedisConnectionError("redis down"))
        is ReconcileFailureClass.LOCAL_REDIS
    )


def test_missing_column_is_schema_mismatch() -> None:
    exc = ProgrammingError(
        "SELECT * FROM orders", {}, Exception('column "account_id" does not exist')
    )
    assert classify_reconcile_error(exc) is ReconcileFailureClass.SCHEMA_MISMATCH
    assert (
        classify_reconcile_error(SchemaMismatchError("orders.account_id 缺失"))
        is ReconcileFailureClass.SCHEMA_MISMATCH
    )


def test_config_errors_are_classified() -> None:
    assert (
        classify_reconcile_error(ValidationError("账号配置缺失"))
        is ReconcileFailureClass.CONFIG_ERROR
    )
    # pydantic 构造需要真实字段，这里用带 config 文本的异常覆盖文本分类路径。
    assert (
        classify_reconcile_error(RuntimeError("invalid trading config: missing front"))
        is ReconcileFailureClass.CONFIG_ERROR
    )


def test_unknown_error_does_not_guess() -> None:
    assert classify_reconcile_error(KeyError("oops")) is ReconcileFailureClass.UNKNOWN
    assert classify_reconcile_error("something odd") is ReconcileFailureClass.UNKNOWN


def test_outcome_marks_broker_diff_and_external_backfill() -> None:
    assert (
        classify_reconcile_outcome(ok=False) is ReconcileFailureClass.BROKER_DIFF
    )
    assert (
        classify_reconcile_outcome(ok=True) is ReconcileFailureClass.NONE
    )
    assert (
        classify_reconcile_outcome(
            ok=True, backfill_stats={"external_orders": 0, "external_trades": 0}
        )
        is ReconcileFailureClass.NONE
    )
    assert (
        classify_reconcile_outcome(
            ok=True, backfill_stats={"external_orders": 2, "external_trades": 0}
        )
        is ReconcileFailureClass.EXTERNAL_BACKFILL
    )
    assert (
        classify_reconcile_outcome(
            ok=True, backfill_stats={"external_orders": 0, "external_trades": 1}
        )
        is ReconcileFailureClass.EXTERNAL_BACKFILL
    )


def test_retry_delay_is_capped() -> None:
    assert retry_delay(1) == 2.0
    assert retry_delay(2) == 4.0
    assert retry_delay(8) == 30.0
    assert retry_delay(0) == 2.0


def test_tracker_increments_retry_and_resets_on_success() -> None:
    tracker = ReconcileStatusTracker()
    first = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    meta = tracker.record(ok=False, checked_at=first, account_id=7)
    assert meta.retry_count == 1
    assert meta.last_sync_at == first.isoformat()
    assert meta.next_retry_at == (first + timedelta(seconds=2)).isoformat()
    assert meta.last_success_at is None

    second = first + timedelta(seconds=2)
    meta = tracker.record(ok=False, checked_at=second, account_id=7)
    assert meta.retry_count == 2
    assert meta.next_retry_at == (second + timedelta(seconds=4)).isoformat()

    third = second + timedelta(seconds=4)
    meta = tracker.record(ok=True, checked_at=third, account_id=7)
    assert meta.retry_count == 0
    assert meta.next_retry_at is None
    assert meta.last_success_at == third.isoformat()
    # 每账号独立
    assert tracker.get(8) is None


def test_tracker_periodic_reconcile_uses_60s() -> None:
    """周期对账：next_retry_at 必须等于 60s 后的下一轮，而不是默认 2s。"""
    tracker = ReconcileStatusTracker()
    now = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    meta = tracker.record(
        ok=False, checked_at=now, account_id=1, retry_delay_seconds=60
    )
    assert meta.next_retry_at == (now + timedelta(seconds=60)).isoformat()


def test_tracker_preflight_schedule_is_10_20_30() -> None:
    """启动预检：实际 sleep 10/20/30s，payload 的 next_retry_at 同步。"""
    tracker = ReconcileStatusTracker()
    now = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    for delay in (10, 20, 30, 30):
        meta = tracker.record(
            ok=False, checked_at=now, account_id=None, retry_delay_seconds=delay
        )
        assert meta.next_retry_at == (now + timedelta(seconds=delay)).isoformat()
    assert meta.retry_count == 4


def test_tracker_resync_schedule_is_2_4_8_16_30() -> None:
    """resync：实际退避 2/4/8/16/30s，payload 的 next_retry_at 同步。"""
    tracker = ReconcileStatusTracker()
    now = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    for delay in (2, 4, 8, 16, 30):
        meta = tracker.record(
            ok=False, checked_at=now, account_id=3, retry_delay_seconds=delay
        )
        assert meta.next_retry_at == (now + timedelta(seconds=delay)).isoformat()


def test_tracker_explicit_next_retry_at_wins_over_delay() -> None:
    """调用方给出精确时间（如立即重跑）时以它为准。"""
    tracker = ReconcileStatusTracker()
    now = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    meta = tracker.record(
        ok=False,
        checked_at=now,
        account_id=3,
        retry_delay_seconds=60,
        next_retry_at=now + timedelta(seconds=7),
    )
    assert meta.next_retry_at == (now + timedelta(seconds=7)).isoformat()
    assert (
        tracker.set_next_retry_at(3, now + timedelta(seconds=9)) is not None
    )
    assert tracker.get(3) is not None
    assert tracker.get(3).next_retry_at == (now + timedelta(seconds=9)).isoformat()  # type: ignore[union-attr]


def test_build_payload_keeps_legacy_fields_and_adds_new_ones() -> None:
    checked_at = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    tracker = ReconcileStatusTracker()
    meta = tracker.record(ok=True, checked_at=checked_at, account_id=7)
    payload = build_reconcile_payload(
        ok=True,
        checked_at=checked_at,
        error=None,
        error_class=ReconcileFailureClass.EXTERNAL_BACKFILL,
        position_diffs=(),
        order_diffs=(),
        trade_diffs=(),
        warnings=("今昨仓不一致",),
        meta=meta,
        backfill_stats={
            "orders": 1,
            "external_orders": 1,
            "trades": 1,
            "external_trades": 1,
            "duplicates": 0,
            "skipped": 0,
        },
    )
    # 旧字段语义不变
    assert payload["ok"] is True
    assert payload["status"] == "ready"
    assert payload["checked_at"] == checked_at.isoformat()
    assert payload["diffs"] == []
    assert payload["warnings"] == ["今昨仓不一致"]
    # 新字段
    assert payload["error_class"] == "EXTERNAL_BACKFILL"
    assert payload["last_sync_at"] == checked_at.isoformat()
    assert payload["last_success_at"] == checked_at.isoformat()
    assert payload["retry_count"] == 0
    assert payload["next_retry_at"] is None
    assert payload["external_orders"] == 1
    assert payload["external_trades"] == 1
    assert payload["backfill_stats"]["orders"] == 1


def test_build_payload_without_backfill_stats_keeps_none() -> None:
    checked_at = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    payload = build_reconcile_payload(
        ok=False,
        checked_at=checked_at,
        error="柜台查询失败",
        error_class=ReconcileFailureClass.QUERY_UNAVAILABLE,
        meta=ReconcileStatusTracker().record(
            ok=False, checked_at=checked_at, account_id=None
        ),
    )
    assert payload["external_orders"] is None
    assert payload["external_trades"] is None
    assert payload["backfill_stats"] is None
    assert payload["retry_count"] == 1


def test_coerce_failure_class_known_and_unknown() -> None:
    """G-01-E2-1：字符串/枚举 → 稳定分类，未知字符串归 UNKNOWN。"""
    assert coerce_failure_class(ReconcileFailureClass.LOCAL_DB) is ReconcileFailureClass.LOCAL_DB
    assert coerce_failure_class("BROKER_DIFF") is ReconcileFailureClass.BROKER_DIFF
    assert coerce_failure_class("not-a-class") is ReconcileFailureClass.UNKNOWN


def test_report_checked_at_parses_iso_and_falls_back() -> None:
    """G-01-E2-1：checked_at 缺失/非法回退调用方传入的 fallback。"""
    fallback = datetime(2026, 1, 1, tzinfo=UTC)
    moment = datetime(2026, 12, 7, 9, 30, tzinfo=UTC)
    assert report_checked_at(moment, fallback) is moment
    assert report_checked_at(moment.isoformat(), fallback) == moment
    assert report_checked_at("", fallback) is fallback
    assert report_checked_at("not-a-date", fallback) is fallback
    assert report_checked_at(None, fallback) is fallback
