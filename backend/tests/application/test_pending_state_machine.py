"""A2c pending 状态机（A2c-E01/E05/E08）。

覆盖：单键唯一、同向覆盖、反向撤销、确认/成交/失效/过期/换月、终态不可变、
审计与统计一致、pending 实现只在共享模块定义。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from futures_trading.common.order_contract import Direction
from futures_trading.trading.application.strategy.pending_execution import (
    CANCELLED_REVERSE,
    CANCELLED_ROLL,
    CONFIRMED,
    EXPIRED,
    FILLED,
    INVALIDATED,
    PENDING,
    SUPERSEDED,
    PendingBook,
)
from futures_trading.trading.domain.model.signal import Signal


def _signal(
    *,
    ts: datetime,
    direction: Direction = Direction.LONG,
    instance_id: str = "bt-1",
    symbol: str = "rb",
    reason: str = "SMA 金叉",
) -> Signal:
    return Signal(instance_id, symbol, direction, ts, reason=reason)


def _register(
    book: PendingBook,
    signal: Signal,
    *,
    created_ts: datetime,
    contract: str = "rb9999",
    intent: str = "OPEN",
):
    return book.register(
        signal,
        intent=intent,
        created_ts=created_ts,
        created_bar_ts=signal.ts,
        signal_interval_minutes=5,
        contract=contract,
    )


def test_same_direction_signal_supersedes_single_pending() -> None:
    book = PendingBook()
    ts = datetime(2026, 1, 5, 9, 0)
    first = _register(book, _signal(ts=ts), created_ts=ts + timedelta(minutes=5))
    second_signal = _signal(ts=ts + timedelta(minutes=5))
    second = _register(
        book, second_signal, created_ts=second_signal.ts + timedelta(minutes=5)
    )

    assert first.status == SUPERSEDED
    assert first.replaced_by_signal_id == second_signal.signal_id
    assert second.status == PENDING
    assert len(book.active()) == 1
    assert book.active()[0] is second


def test_reverse_signal_cancels_old_pending() -> None:
    book = PendingBook()
    ts = datetime(2026, 1, 5, 9, 0)
    first = _register(book, _signal(ts=ts), created_ts=ts + timedelta(minutes=5))
    reverse = _signal(ts=ts + timedelta(minutes=5), direction=Direction.SHORT)
    second = _register(
        book, reverse, created_ts=reverse.ts + timedelta(minutes=5)
    )

    assert first.status == CANCELLED_REVERSE
    assert first.replaced_by_signal_id == reverse.signal_id
    assert second.signal.direction is Direction.SHORT
    assert len(book.active()) == 1


def test_confirm_fill_is_terminal_and_idempotent() -> None:
    book = PendingBook()
    ts = datetime(2026, 1, 5, 9, 0)
    pending = _register(book, _signal(ts=ts), created_ts=ts + timedelta(minutes=5))

    book.confirm(
        pending,
        decision_bar_ts=ts + timedelta(minutes=15),
        confirmation_input_ts=ts + timedelta(minutes=15),
        exec_bar_open=Decimal("3500"),
    )
    assert pending.status == CONFIRMED
    assert pending.reached_confirmation

    book.finish(
        pending,
        FILLED,
        "FILLED",
        fill_ts=ts + timedelta(minutes=15),
        fill_price=Decimal("3501"),
    )
    assert pending.status == FILLED
    assert book.has_any() is False

    # 终态不可再变更：重复 finish 只能返回原状态。
    book.finish(pending, EXPIRED, "SIGNAL_EXPIRED")
    assert pending.status == FILLED
    assert pending.reason == "FILLED"


def test_invalidated_and_expired_are_distinct_terminal_states() -> None:
    book = PendingBook()
    ts = datetime(2026, 1, 5, 9, 0)
    invalid = _register(book, _signal(ts=ts), created_ts=ts + timedelta(minutes=5))
    book.finish(invalid, INVALIDATED, "SIGNAL_INVALIDATED")

    expired = _register(
        book,
        _signal(ts=ts + timedelta(minutes=5)),
        created_ts=ts + timedelta(minutes=10),
    )
    book.expire_all("SIGNAL_EXPIRED")

    assert invalid.status == INVALIDATED
    assert expired.status == EXPIRED
    assert book.has_any() is False
    stats = book.stats()
    assert stats["invalidated"] == 1
    assert stats["expired"] == 1
    assert stats["pending"] == 0


def test_roll_cancel_has_priority_and_audit_reason() -> None:
    book = PendingBook()
    ts = datetime(2026, 1, 5, 9, 0)
    pending = _register(book, _signal(ts=ts), created_ts=ts + timedelta(minutes=5))

    assert book.cancel_roll("rb") == 1
    assert pending.status == CANCELLED_ROLL
    assert pending.reason == "CANCELLED_BY_ROLL"
    assert book.has_any() is False


def test_stats_match_audit_rows() -> None:
    book = PendingBook()
    ts = datetime(2026, 1, 5, 9, 0)
    first = _register(book, _signal(ts=ts), created_ts=ts + timedelta(minutes=5))
    fill = _register(
        book,
        _signal(ts=ts + timedelta(minutes=5)),
        created_ts=ts + timedelta(minutes=10),
    )
    book.confirm(
        fill,
        decision_bar_ts=ts + timedelta(minutes=15),
        confirmation_input_ts=ts + timedelta(minutes=15),
        exec_bar_open=Decimal("3500"),
    )
    book.finish(
        fill,
        FILLED,
        "FILLED",
        fill_ts=ts + timedelta(minutes=15),
        fill_price=Decimal("3501"),
    )
    reverse = _signal(ts=ts + timedelta(minutes=20), direction=Direction.SHORT)
    _register(book, reverse, created_ts=ts + timedelta(minutes=25))
    book.finish(
        book.active()[0], INVALIDATED, "SIGNAL_INVALIDATED"
    )

    rows = book.audit_rows()
    stats = book.stats()
    assert stats["created"] == len(rows) == 3
    assert stats["superseded"] == 1
    assert stats["filled"] == stats["executed"] == 1
    assert stats["invalidated"] == 1
    assert stats["replaced"] == 1
    assert stats["cancelled"] == 1  # 覆盖也属于取消族，但与 replaced 分开统计
    assert {row["status"] for row in rows} == {SUPERSEDED, FILLED, INVALIDATED}
    assert all(row["signal_id"] for row in rows)
    assert all(row["pending_key"] == "bt-1|rb|trend_atr" for row in rows)
    assert first.status == SUPERSEDED


def test_pending_implementation_exists_only_in_shared_module() -> None:
    """A2c-E08：pending 状态机只在 application/strategy/pending_execution.py 定义。"""
    root = Path(__file__).resolve().parents[2] / "src" / "futures_trading"
    definitions: list[str] = []
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "class PendingBook" in source or "class PendingIntent" in source:
            definitions.append(str(path.relative_to(root)))
    assert definitions == [
        "trading/application/strategy/pending_execution.py"
    ], definitions

    runtime = (root / "trading/application/strategy/backtest/builtin_signal_runtime.py").read_text(
        encoding="utf-8"
    )
    assert "PendingBook" in runtime
    assert "class Pending" not in runtime

    for forbidden in (
        "trading/application/strategy/backtest/engine.py",
        "trading/router/backtest.py",
        "trading/application/strategy/backtest/scan.py",
    ):
        source = (root / forbidden).read_text(encoding="utf-8")
        assert "class Pending" not in source, forbidden
        assert "PendingBook" not in source, forbidden
