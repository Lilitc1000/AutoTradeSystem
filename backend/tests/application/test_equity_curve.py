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
    _trade_metrics,
    build_equity_curve,
)
from futures_trading.trading.application.projections import (
    RealizedClose,
    close_trade_pnls,
)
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


def _close(contract: str, pnl: str) -> RealizedClose:
    return RealizedClose(
        contract=contract,
        direction="SHORT",
        offset="CLOSE",
        quantity=Decimal("1"),
        price=Decimal("0"),
        pnl=Decimal(pnl),
        ts=None,
    )


def test_trade_metrics_uses_contract_multiplier() -> None:
    metrics = _trade_metrics(
        [
            _close("rb2701", "10"),  # 10 点 × rb 乘数 10 = +100
            _close("rb2701", "-4"),  # -4 点 × 10 = -40
        ]
    )
    assert metrics["expectancy"] == Decimal("30.000000")
    assert metrics["profit_factor"] == Decimal("2.500000")
    assert metrics["win_rate"] == Decimal("0.500000")
    assert metrics["trade_count"] == 2
    assert metrics["max_consecutive_losses"] == 1


def test_trade_metrics_unknown_multiplier_returns_null_amounts() -> None:
    # 未注册品种（zz）乘数未知：不得按 1 元/点冒充金额，期望值/盈亏比置空。
    metrics = _trade_metrics(
        [
            _close("rb2701", "10"),
            _close("zz2701", "5"),
        ]
    )
    assert metrics["expectancy"] is None
    assert metrics["profit_factor"] is None
    # 胜率/交易次数/连续亏损只依赖盈亏符号，不受乘数未知影响。
    assert metrics["win_rate"] == Decimal("1.000000")
    assert metrics["trade_count"] == 2
    assert metrics["max_consecutive_losses"] == 0


def test_trade_metrics_all_unknown_multipliers_returns_null_amounts() -> None:
    metrics = _trade_metrics([_close("zz2701", "5")])
    assert metrics["expectancy"] is None
    assert metrics["profit_factor"] is None
    assert metrics["win_rate"] == Decimal("1.000000")
    assert metrics["trade_count"] == 1


def test_equity_metrics_known_values() -> None:
    series = EquitySeries(
        days=(date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)),
        equities=(Decimal("100000"), Decimal("110000"), Decimal("105000")),
    )
    metrics = _equity_metrics(series)
    assert set(metrics) == set(METRIC_FIELDS)
    assert Decimal(metrics["total_return"]) == Decimal("0.05")
    # 总盈亏金额 = 期末权益 − 期初权益，按金额保留 2 位。
    assert metrics["total_pnl"] == Decimal("5000.00")
    assert float(metrics["max_drawdown"]) == pytest.approx(-0.0454545, abs=1e-6)
    assert metrics["max_drawdown_duration_days"] == 1
    # 交易级字段未由纯函数填充（由 _trade_metrics 负责）。
    for name in ("profit_factor", "win_rate", "expectancy", "trade_count", "max_consecutive_losses"):
        assert metrics[name] is None


def test_equity_metrics_total_pnl_negative_is_quantized() -> None:
    metrics = _equity_metrics(
        EquitySeries(
            days=(date(2026, 11, 2), date(2026, 11, 3)),
            equities=(Decimal("100000"), Decimal("98500.555")),
        )
    )
    assert metrics["total_pnl"] == Decimal("-1499.45")


def test_equity_metrics_total_pnl_survives_non_positive_start() -> None:
    # 期初权益非正时比例收益不可算，但金额差仍可给出，不应连带置空。
    metrics = _equity_metrics(
        EquitySeries(
            days=(date(2026, 11, 2), date(2026, 11, 3)),
            equities=(Decimal("0"), Decimal("100")),
        )
    )
    assert metrics["total_pnl"] == Decimal("100.00")
    assert metrics["total_return"] is None


def test_equity_metrics_insufficient_points_returns_null() -> None:
    one_point = _equity_metrics(
        EquitySeries(days=(date(2026, 11, 2),), equities=(Decimal("100000"),))
    )
    assert all(one_point[name] is None for name in METRIC_FIELDS)
    assert one_point["total_pnl"] is None

    empty = _equity_metrics(EquitySeries(days=(), equities=()))
    assert all(empty[name] is None for name in METRIC_FIELDS)
    assert empty["total_pnl"] is None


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


async def _seed_night_session(db: Database) -> None:
    """播种跨 21:00 界的开平仓（CST）：

    11-02 21:30 开多 / 11-03 10:00 平多 → 同属 11-03 交易日；
    11-03 21:30 开多 / 11-04 10:00 平多 → 同属 11-04 交易日。
    """
    rows = (
        ("night-open-1", "LONG", "OPEN", datetime(2026, 11, 2, 13, 30, tzinfo=UTC), "3000"),
        ("night-close-1", "SHORT", "CLOSE", datetime(2026, 11, 3, 2, 0, tzinfo=UTC), "3010"),
        ("night-open-2", "LONG", "OPEN", datetime(2026, 11, 3, 13, 30, tzinfo=UTC), "3020"),
        ("night-close-2", "SHORT", "CLOSE", datetime(2026, 11, 4, 2, 0, tzinfo=UTC), "3030"),
    )
    async with db.session() as session:
        session.add(
            models.TradeAccount(
                id=ACCOUNT_ID,
                name="equity-night-account",
                broker_id="9999",
                user_id="equity-night-agent",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front="tcp://td",
            )
        )
        await session.flush()
        for index, (order_id, direction, offset, ts, price) in enumerate(rows):
            order = models.Order(
                order_id=order_id,
                idempotency_key=f"{order_id}-k",
                account_id=ACCOUNT_ID,
                instance_id="night-instance",
                contract="rb2701",
                symbol="rb",
                direction=direction,
                offset=offset,
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal(price),
                status="FILLED",
                filled_quantity=Decimal("1"),
                avg_fill_price=Decimal(price),
            )
            session.add(order)
            await session.flush()
            session.add(
                models.Trade(
                    order_pk=order.id,
                    account_id=ACCOUNT_ID,
                    quantity=Decimal("1"),
                    price=Decimal(price),
                    trade_id=f"night-t{index}",
                    ts=ts,
                )
            )


async def test_build_equity_curve_trade_range_follows_trading_day(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_night_session(db)
    monkeypatch.setattr(equity_module, "database", db)

    # 11-03 交易日：11-02 21:30 的夜盘开仓必须计入，才能与 11-03 日盘平仓配对。
    first = await build_equity_curve(
        ACCOUNT_ID, start=date(2026, 11, 3), end=date(2026, 11, 3)
    )
    assert first["metrics"]["trade_count"] == 1
    assert Decimal(first["metrics"]["expectancy"]) == Decimal("100.000000")

    # 11-03 21:30 的成交属于 11-04 交易日，不落进 [11-03, 11-03]；
    # 11-04 区间同样包含前一夜盘开仓。
    second = await build_equity_curve(
        ACCOUNT_ID, start=date(2026, 11, 4), end=date(2026, 11, 4)
    )
    assert second["metrics"]["trade_count"] == 1
    assert Decimal(second["metrics"]["expectancy"]) == Decimal("100.000000")

    # 跨区间：11-03 / 11-04 两个交易日各 1 笔平仓，不串区间。
    both = await build_equity_curve(
        ACCOUNT_ID, start=date(2026, 11, 3), end=date(2026, 11, 4)
    )
    assert both["metrics"]["trade_count"] == 2
    assert Decimal(both["metrics"]["expectancy"]) == Decimal("100.000000")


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
    # 序列化为字符串；期初 100000 → 期末 105000（11-04 无 equity 不插值）。
    assert result["metrics"]["total_pnl"] == "5000.00"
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
    assert filtered["metrics"]["total_pnl"] is None
    # 交易级也按范围过滤：11-03 只有平仓成交（无开仓），FIFO 无可配对 → null。
    assert filtered["metrics"]["trade_count"] is None

    empty = await build_equity_curve(
        ACCOUNT_ID, start=date(2026, 12, 1), end=date(2026, 12, 2)
    )
    assert empty["points"] == []
    assert empty["missing"]["insufficient_points"] is True
    assert all(empty["metrics"][name] is None for name in METRIC_FIELDS)
