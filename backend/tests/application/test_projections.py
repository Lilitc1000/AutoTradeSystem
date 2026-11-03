"""投影纯函数测试（P1）：持仓推导 / 今夕划分 / 平仓拆分 / 账户估算。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from futures_trading.trading.application.projections import (
    closeable_quantity,
    estimate_account,
    project_trades,
    split_close_plans,
    trading_day_start,
)


def _trade(
    direction: str,
    offset: str,
    quantity: str,
    price: str,
    ts: str,
    contract: str = "rb2701",
    instance_id: str = "manual",
) -> dict[str, object]:
    return {
        "instance_id": instance_id,
        "contract": contract,
        "symbol": "rb",
        "direction": direction,
        "offset": offset,
        "quantity": quantity,
        "price": price,
        "ts": ts,
    }


class TestTradingDayStart:
    def test_before_21h_belongs_to_previous_evening(self) -> None:
        # CST 周三 14:00（UTC 06:00）→ 交易日开始于周二 21:00 CST（UTC 13:00 周二）
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        start = trading_day_start(now)
        assert (start.hour, start.day) == (13, 20)

    def test_after_21h_same_evening(self) -> None:
        # CST 周三 22:30（UTC 14:30）→ 交易日开始于周三 21:00 CST
        now = datetime(2026, 10, 21, 14, 30, tzinfo=UTC)
        start = trading_day_start(now)
        assert (start.hour, start.day) == (13, 21)

    def test_night_session_counts_as_today(self) -> None:
        # CST 周四 01:00（夜盘，UTC 周三 17:00）仍属周三交易日 → 边界周三 21:00 CST
        now = datetime(2026, 10, 21, 17, 0, tzinfo=UTC)
        start = trading_day_start(now)
        assert (start.hour, start.day) == (13, 21)


class TestProjectTrades:
    def test_open_long_then_close_partial(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)  # CST 14:00
        trades = [
            _trade("LONG", "OPEN", "3", "3000", "2026-10-21T01:30:00+00:00"),  # CST 09:30 今仓
            _trade("SHORT", "CLOSE", "1", "3050", "2026-10-21T02:00:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        assert len(projection.positions) == 1
        position = projection.positions[0]
        assert position.direction == "LONG"
        assert position.quantity == Decimal("2")
        assert position.today_quantity == Decimal("2")
        assert position.yesterday_quantity == Decimal("0")
        assert position.avg_price == Decimal("3000")
        # 已实现：(3050-3000)×1 = 50
        assert projection.realized_pnl == Decimal("50")

    def test_yesterday_and_today_split_fifo_close(self) -> None:
        """昨仓先开 → 平仓先扣昨仓（先开先平）。"""
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)  # CST 14:00，边界=昨日 13:00 UTC
        trades = [
            _trade("LONG", "OPEN", "2", "3000", "2026-10-20T01:00:00+00:00"),  # 昨日
            _trade("LONG", "OPEN", "1", "3100", "2026-10-21T01:30:00+00:00"),  # 今日
            _trade("SHORT", "CLOSE", "1", "3200", "2026-10-21T02:00:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        position = projection.positions[0]
        assert position.quantity == Decimal("2")
        assert position.yesterday_quantity == Decimal("1")  # 先平昨
        assert position.today_quantity == Decimal("1")
        assert position.avg_price == Decimal("3050")  # 昨1@3000 + 今1@3100
        # 已实现按先开先平：平的昨仓 (3200-3000)×1 = 200
        assert projection.realized_pnl == Decimal("200")

    def test_short_position_pnl_sign(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("SHORT", "OPEN", "2", "3000", "2026-10-21T01:30:00+00:00"),
            _trade("LONG", "CLOSE", "2", "2900", "2026-10-21T02:00:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        assert projection.positions == ()
        assert projection.realized_pnl == Decimal("200")  # 空头下跌盈利

    def test_flat_after_full_close(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-10-21T01:30:00+00:00"),
            _trade("SHORT", "CLOSE", "1", "3010", "2026-10-21T02:00:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        assert projection.positions == ()
        assert projection.realized_pnl == Decimal("10")

    def test_multiple_contracts_and_instances(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-10-21T01:30:00+00:00", contract="rb2701"),
            _trade("LONG", "OPEN", "2", "800", "2026-10-21T01:30:00+00:00", contract="i2701", instance_id="s1"),
        ]
        projection = project_trades(trades, now=now)
        assert len(projection.positions) == 2
        assert {p.contract for p in projection.positions} == {"rb2701", "i2701"}


class TestCloseSplit:
    def _positions(self, today: str, yesterday: str, contract: str = "rb2701") -> list:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = []
        if yesterday != "0":
            trades.append(
                _trade("LONG", "OPEN", yesterday, "3000", "2026-10-20T01:00:00+00:00", contract=contract)
            )
        if today != "0":
            trades.append(
                _trade("LONG", "OPEN", today, "3100", "2026-10-21T01:30:00+00:00", contract=contract)
            )
        return list(project_trades(trades, now=now).positions)

    def test_shfe_split_yesterday_first(self) -> None:
        plans = split_close_plans("rb2701", "SHORT", Decimal("3"), self._positions("1", "2"), is_shfe=True)
        assert plans == [("CLOSE_YESTERDAY", Decimal("2")), ("CLOSE_TODAY", Decimal("1"))]

    def test_shfe_partial_close_today_only(self) -> None:
        plans = split_close_plans("rb2701", "SHORT", Decimal("1"), self._positions("2", "2"), is_shfe=True)
        assert plans == [("CLOSE_YESTERDAY", Decimal("1"))]

    def test_non_shfe_single_close(self) -> None:
        positions = self._positions("1", "1", contract="i2701")
        plans = split_close_plans("i2701", "SHORT", Decimal("2"), positions, is_shfe=False)
        assert plans == [("CLOSE", Decimal("2"))]

    def test_over_close_rejected(self) -> None:
        assert split_close_plans("rb2701", "SHORT", Decimal("5"), self._positions("1", "1"), is_shfe=True) == []

    def test_zero_quantity_rejected(self) -> None:
        assert split_close_plans("rb2701", "SHORT", Decimal("0"), self._positions("1", "1"), is_shfe=True) == []

    def test_closeable_aggregates_instances(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-10-20T01:00:00+00:00", instance_id="a"),
            _trade("LONG", "OPEN", "1", "3000", "2026-10-21T01:30:00+00:00", instance_id="b"),
        ]
        positions = list(project_trades(trades, now=now).positions)
        today, yesterday = closeable_quantity(positions, "rb2701", "LONG")
        assert (today, yesterday) == (Decimal("1"), Decimal("1"))


class TestEstimateAccount:
    def test_equity_margin_risk(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "2", "3000", "2026-10-21T01:30:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        estimate = estimate_account(
            projection,
            {"rb": Decimal("3100")},
            {"rb": (Decimal("10"), Decimal("0.12"))},
            Decimal("1000000"),
        )
        # 浮动：(3100-3000)×2×10 = 2000；保证金：2×3100×10×0.12 = 7440
        assert estimate.unrealized == Decimal("2000")
        assert estimate.margin_used == Decimal("7440")
        assert estimate.equity == Decimal("1002000")
        assert estimate.risk_ratio == Decimal("7440") / Decimal("1002000")

    def test_no_position_flat_account(self) -> None:
        projection = project_trades([], now=datetime(2026, 10, 21, 6, 0, tzinfo=UTC))
        estimate = estimate_account(projection, {}, {}, Decimal("500000"))
        assert estimate.equity == Decimal("500000")
        assert estimate.margin_used == Decimal("0")
        assert estimate.risk_ratio == Decimal("0")


def test_account_aggregation_nets_cross_instance() -> None:
    """保护单平仓使用 protective 实例，账户持仓仍应和开仓实例净额相抵。"""
    trades = [
        {"instance_id": "strategy-a", "contract": "rb2701", "symbol": "rb",
         "direction": "LONG", "offset": "OPEN", "quantity": "1", "price": "3000",
         "ts": "2026-11-03T09:00:00+08:00"},
        {"instance_id": "protective", "contract": "rb2701", "symbol": "rb",
         "direction": "SHORT", "offset": "CLOSE", "quantity": "1", "price": "3010",
         "ts": "2026-11-03T09:01:00+08:00"},
    ]
    plain = project_trades(trades)
    account = project_trades([{**t, "instance_id": "__account__"} for t in trades])
    assert sum(p.quantity for p in plain.positions) == 1
    assert sum(p.quantity for p in account.positions) == 0
