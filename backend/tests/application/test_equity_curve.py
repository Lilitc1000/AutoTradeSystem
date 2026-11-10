"""C21 结算权益曲线与指标：FIFO 平仓口径、缺失日、不插值、已知值。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from futures_trading.trading.application import equity_curve as equity_module
from futures_trading.trading.application.equity_curve import (
    METRIC_FIELDS,
    EquitySeries,
    _equity_metrics,
    build_equity_curve,
)
from futures_trading.trading.application.projections import close_trade_pnls
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

ACCOUNT_ID = 71001


def _trade(
    *, ts: str, direction: str, offset: str, quantity: str, price: str
) -> dict[str, object]:
    return {
        "contract": "rb2701",
        "direction": direction,
        "offset": offset,
        "quantity": quantity,
        "price": price,
        "ts": ts,
    }


def test_close_trade_pnls_fifo_and_offsets() -> None:
    trades = [
        _trade(ts="2026-11-02T10:00:00+00:00", direction="LONG", offset="OPEN", quantity="2", price="3000"),
        _trade(ts="2026-11-02T11:00:00+00:00", direction="SHORT", offset="CLOSE", quantity="1", price="3010"),
        _trade(ts="2026-11-03T10:00:00+00:00", direction="SHORT", offset="CLOSE", quantity="1", price="2990"),
    ]
    closed = close_trade_pnls(trades)
    assert [item.pnl for item in closed] == [Decimal("10"), Decimal("-10")]
    assert [item.quantity for item in closed] == [Decimal("1"), Decimal("1")]


def test_close_trade_pnls_close_today_without_today_position_is_ignored() -> None:
    trades = [
        _trade(ts="2026-11-02T10:00:00+00:00", direction="LONG", offset="OPEN", quantity="1", price="3000"),
        _trade(ts="2026-11-03T10:00:00+00:00", direction="SHORT", offset="CLOSE_TODAY", quantity="1", price="3010"),
    ]
    # 11-03 的今日仓为 0（开仓在上一交易日），平今不可配对 → 不产生平仓成交。
    assert close_trade_pnls(trades) == []


def test_equity_metrics_known_values() -> None:
    series = EquitySeries(
        days=(date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)),
        equities=(Decimal("100000"), Decimal("110000"), Decimal("105000")),
    )
    metrics = _equity_metrics(series)
    assert set(metrics) == set(METRIC_FIELDS)
    assert Decimal(metrics["total_return"]) == Decimal("0.05")
    assert float(metrics["max_drawdown"]) == pytest.approx(-0.0454545, abs=1e-6)
    assert metrics["max_drawdown_duration_days"] == 1
    # 交易级字段未由纯函数填充（由 _trade_metrics 负责）。
    for name in ("profit_factor", "win_rate", "expectancy", "trade_count", "max_consecutive_losses"):
        assert metrics[name] is None


def test_equity_metrics_insufficient_points_returns_null() -> None:
    metrics = _equity_metrics(
        EquitySeries(days=(date(2026, 11, 2),), equities=(Decimal("100000"),))
    )
    assert all(metrics[name] is None for name in METRIC_FIELDS)


async def _seed(db: Database) -> None:
    async with db.session() as session:
        session.add(
            models.TradeAccount(
                id=ACCOUNT_ID,
                name="equity-account",
                broker_id="9999",
                user_id="equity-agent",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front="tcp://td",
            )
        )
        await session.flush()
        for day, equity in (
            (2, "100000"),
            (3, "110000"),
            (4, None),
            (5, "105000"),
        ):
            summary: dict[str, object] = {"ok": True}
            if equity is not None:
                summary["equity"] = equity
            session.add(
                models.Settlement(
                    account_id=ACCOUNT_ID,
                    date=datetime(2026, 11, day, tzinfo=UTC),
                    source="ctp",
                    diff_summary=summary,
                )
            )
        order = models.Order(
            order_id="equity-open",
            idempotency_key="equity-open-k",
            account_id=ACCOUNT_ID,
            instance_id="equity-instance",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal("1"),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                account_id=ACCOUNT_ID,
                quantity=Decimal("1"),
                price=Decimal("3000"),
                trade_id="equity-t1",
                ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
            )
        )
        close = models.Order(
            order_id="equity-close",
            idempotency_key="equity-close-k",
            account_id=ACCOUNT_ID,
            instance_id="equity-instance",
            contract="rb2701",
            symbol="rb",
            direction="SHORT",
            offset="CLOSE",
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal("3010"),
            status="FILLED",
            filled_quantity=Decimal("1"),
            avg_fill_price=Decimal("3010"),
        )
        session.add(close)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=close.id,
                account_id=ACCOUNT_ID,
                quantity=Decimal("1"),
                price=Decimal("3010"),
                trade_id="equity-t2",
                ts=datetime(2026, 11, 3, 10, 0, tzinfo=UTC),
            )
        )


async def test_build_equity_curve_uses_settlements_without_interpolation(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    monkeypatch.setattr(equity_module, "database", db)

    result = await build_equity_curve(ACCOUNT_ID)
    assert result["metrics_source"] == "settlements"
    assert result["range"] == {"start": "2026-11-02", "end": "2026-11-05"}
    # 11-04 无 equity：不插值，只跳过并计入 missing。
    assert [point["date"] for point in result["points"]] == [
        "2026-11-02",
        "2026-11-03",
        "2026-11-05",
    ]
    assert result["missing"] == {
        "days_without_equity": 1,
        "insufficient_points": False,
    }
    assert Decimal(result["metrics"]["total_return"]) == Decimal("0.05")
    # 交易级：1 笔平仓，+10 点 × rb 乘数 10 = +100。
    assert result["metrics"]["trade_count"] == 1
    assert Decimal(result["metrics"]["win_rate"]) == Decimal("1.000000")
    assert Decimal(result["metrics"]["expectancy"]) == Decimal("100.000000")
    assert result["metrics"]["max_consecutive_losses"] == 0
    assert result["metrics"]["profit_factor"] is None


async def test_build_equity_curve_date_filter_and_empty_range(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    monkeypatch.setattr(equity_module, "database", db)

    filtered = await build_equity_curve(
        ACCOUNT_ID, start=date(2026, 11, 3), end=date(2026, 11, 3)
    )
    assert [point["date"] for point in filtered["points"]] == ["2026-11-03"]
    assert filtered["missing"]["insufficient_points"] is True
    assert filtered["metrics"]["total_return"] is None
    # 交易级也按范围过滤：11-03 只有平仓成交（无开仓），FIFO 无可配对 → null。
    assert filtered["metrics"]["trade_count"] is None

    empty = await build_equity_curve(
        ACCOUNT_ID, start=date(2026, 12, 1), end=date(2026, 12, 2)
    )
    assert empty["points"] == []
    assert empty["missing"]["insufficient_points"] is True
    assert all(empty["metrics"][name] is None for name in METRIC_FIELDS)
