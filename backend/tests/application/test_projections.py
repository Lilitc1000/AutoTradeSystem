"""投影纯函数测试（P1）：持仓推导 / 今夕划分 / 平仓拆分 / 账户估算。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from futures_trading.trading.application.execution.projections import (
    PNL_SOURCE_FIFO,
    PNL_SOURCE_NOT_APPLICABLE,
    PNL_SOURCE_UNKNOWN,
    closeable_quantity,
    estimate_account,
    project_account_trades,
    project_trades,
    split_close_plans,
    trade_pnl,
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
    account_id: str | None = None,
) -> dict[str, object]:
    trade: dict[str, object] = {
        "instance_id": instance_id,
        "contract": contract,
        "symbol": "rb",
        "direction": direction,
        "offset": offset,
        "quantity": quantity,
        "price": price,
        "ts": ts,
    }
    if account_id is not None:
        trade["account_id"] = account_id
    return trade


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

    def test_close_today_only_reduces_today_bucket(self) -> None:
        """W2-03：今日开 2 → CLOSE_TODAY 1 → today=1/yesterday=0（不误扣昨仓）。"""
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "2", "3000", "2026-10-21T01:30:00+00:00"),
            _trade("SHORT", "CLOSE_TODAY", "1", "3050", "2026-10-21T02:00:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        position = projection.positions[0]
        assert position.quantity == Decimal("1")
        assert position.today_quantity == Decimal("1")
        assert position.yesterday_quantity == Decimal("0")
        assert position.avg_price == Decimal("3000")
        assert projection.realized_pnl == Decimal("50")

    def test_close_today_does_not_touch_yesterday_bucket(self) -> None:
        """W2-03：只有昨仓时 CLOSE_TODAY 不得误扣昨仓（只扣可扣今仓）。"""
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-10-20T01:00:00+00:00"),  # 昨仓
            _trade("SHORT", "CLOSE_TODAY", "1", "3050", "2026-10-21T02:00:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        position = projection.positions[0]
        assert position.quantity == Decimal("1")
        assert position.today_quantity == Decimal("0")
        assert position.yesterday_quantity == Decimal("1")
        assert projection.realized_pnl == Decimal("0")

    def test_close_yesterday_only_reduces_yesterday_bucket(self) -> None:
        """W2-03：昨 1 + 今 1 → CLOSE_YESTERDAY 1 → yesterday=0/today=1。"""
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-10-20T01:00:00+00:00"),
            _trade("LONG", "OPEN", "1", "3100", "2026-10-21T01:30:00+00:00"),
            _trade("SHORT", "CLOSE_YESTERDAY", "1", "3200", "2026-10-21T02:00:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        position = projection.positions[0]
        assert position.quantity == Decimal("1")
        assert position.today_quantity == Decimal("1")
        assert position.yesterday_quantity == Decimal("0")
        assert position.avg_price == Decimal("3100")
        # 昨仓成本 3000，平仓价 3200 → 200
        assert projection.realized_pnl == Decimal("200")

    def test_plain_close_non_shfe_does_not_misdeduct_today(self) -> None:
        """W2-03：非 SHFE 通用 CLOSE 无昨仓时只扣今仓，不把今仓算成昨仓。"""
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "2", "3000", "2026-10-21T01:30:00+00:00", contract="i2701"),
            _trade("SHORT", "CLOSE", "1", "3050", "2026-10-21T02:00:00+00:00", contract="i2701"),
        ]
        projection = project_trades(trades, now=now)
        position = projection.positions[0]
        assert position.contract == "i2701"
        assert position.quantity == Decimal("1")
        assert position.today_quantity == Decimal("1")
        assert position.yesterday_quantity == Decimal("0")
        assert projection.realized_pnl == Decimal("50")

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


class TestProjectAccountTrades:
    """账号级投影：跨实例净额，且不改变实例级投影的默认语义。"""

    def test_three_instance_opens_and_manual_close_nets_flat(self) -> None:
        """3 个策略实例各开 1 手 + manual 平 3 手 → 账号级为 0。"""
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:00:00+08:00",
                   instance_id="strategy-a"),
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:01:00+08:00",
                   instance_id="strategy-b"),
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:02:00+08:00",
                   instance_id="strategy-c"),
            _trade("SHORT", "CLOSE", "3", "3010", "2026-11-03T09:03:00+08:00",
                   instance_id="manual"),
        ]
        assert project_account_trades(trades).positions == ()
        # 实例级口径不变：手工平仓单找不到同实例持仓被跳过，3 条开仓腿残留
        assert len(project_trades(trades).positions) == 3

    def test_strategy_open_and_protective_close_nets_flat(self) -> None:
        """策略开仓 + 保护单实例平仓（CLOSE_TODAY）→ 账号级为 0。"""
        trades = [
            _trade("LONG", "OPEN", "2", "3000", "2026-11-03T09:00:00+08:00",
                   instance_id="strategy-a"),
            _trade("SHORT", "CLOSE_TODAY", "2", "3010", "2026-11-03T09:05:00+08:00",
                   instance_id="protective"),
        ]
        assert project_account_trades(trades).positions == ()
        # 实例级：保护单实例的平仓腿找不到同实例多头，开仓腿残留
        assert len(project_trades(trades).positions) == 1

    def test_manual_open_and_strategy_close_nets_flat(self) -> None:
        """手工开仓 + 策略平仓 → 账号级为 0。"""
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:00:00+08:00",
                   instance_id="manual"),
            _trade("SHORT", "CLOSE", "1", "3020", "2026-11-03T09:10:00+08:00",
                   instance_id="strategy-a"),
        ]
        assert project_account_trades(trades).positions == ()
        assert len(project_trades(trades).positions) == 1

    def test_long_and_short_are_not_netted_into_one_leg(self) -> None:
        """不同合约的多空持仓分别保留，不合并成单条净数量。"""
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:00:00+08:00",
                   instance_id="strategy-a"),
            _trade("SHORT", "OPEN", "1", "2000", "2026-11-03T09:01:00+08:00",
                   instance_id="strategy-b", contract="hc2701"),
        ]
        positions = project_account_trades(trades).positions
        assert {(p.contract, p.direction, p.quantity) for p in positions} == {
            ("rb2701", "LONG", Decimal("1")),
            ("hc2701", "SHORT", Decimal("1")),
        }

    def test_account_ids_are_isolated(self) -> None:
        """同一合约不同账号的多空成交不得互抵。"""
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:00:00+08:00",
                   instance_id="manual", account_id="1"),
            _trade("SHORT", "OPEN", "1", "3000", "2026-11-03T09:01:00+08:00",
                   instance_id="manual", account_id="2"),
        ]
        positions = project_account_trades(trades).positions
        assert {(p.direction, p.quantity) for p in positions} == {
            ("LONG", Decimal("1")),
            ("SHORT", Decimal("1")),
        }

    def test_same_contract_same_direction_in_two_accounts_is_not_merged(self) -> None:
        """318/331 同合约同方向各 1 手 → 两条腿各 1 手，不合并成一行 2 手。"""
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:00:00+08:00",
                   instance_id="s318", account_id="318"),
            _trade("LONG", "OPEN", "1", "3010", "2026-11-03T09:01:00+08:00",
                   instance_id="s331", account_id="331"),
        ]
        positions = project_account_trades(trades).positions
        assert len(positions) == 2
        assert [(p.contract, p.direction, p.quantity) for p in positions] == [
            ("rb2701", "LONG", Decimal("1")),
            ("rb2701", "LONG", Decimal("1")),
        ]

    def test_single_account_still_nets_across_instances_with_account_id(self) -> None:
        """账号级键含 account_id 后，同一账号跨实例仍净额（不影响单账号口径）。"""
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:00:00+08:00",
                   instance_id="s318-open", account_id="318"),
            _trade("SHORT", "CLOSE", "1", "3020", "2026-11-03T09:05:00+08:00",
                   instance_id="s318-close", account_id="318"),
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:06:00+08:00",
                   instance_id="s331-open", account_id="331"),
        ]
        positions = project_account_trades(trades).positions
        # 318 内部跨实例开/平互抵为 0；331 不受影响，只剩自己 1 手。
        assert [(p.direction, p.quantity) for p in positions] == [
            ("LONG", Decimal("1")),
        ]
        assert project_account_trades(trades).realized_pnl == Decimal("20")

    def test_instance_projection_and_input_are_unchanged(self) -> None:
        """默认实例级语义与输入均不受账号级投影影响。"""
        trades = [
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:00:00+08:00",
                   instance_id="strategy-a"),
            _trade("LONG", "OPEN", "1", "3000", "2026-11-03T09:01:00+08:00",
                   instance_id="strategy-b"),
        ]
        snapshot = [dict(trade) for trade in trades]
        account = project_account_trades(trades)
        plain = project_trades(trades)
        assert trades == snapshot
        assert len(account.positions) == 1
        assert {p.instance_id for p in plain.positions} == {"strategy-a", "strategy-b"}


class TestCrossDayReplay:
    """B5：历史成交跨多个交易日重放时，今昨桶必须按成交所属交易日滚动。

    回归现场：trades.ts 为 11-01/11-02，重启时 now=11-04；旧实现用单一
    now 判断 is_today，历史 CLOSE_TODAY 全部只扣 today(0) → 3 笔平今失效，
    本地凭空残留 LONG 3。
    """

    def test_cross_day_replay_close_today_matches_trade_day_not_now(self) -> None:
        now = datetime(2026, 11, 4, 12, 9, 51, tzinfo=UTC)  # CST 11-04 20:09
        trades = [
            # CST 11-02 16:36 / 18:12，均属于 11-01 21:00 起点的交易日
            _trade("LONG", "OPEN", "1", "3000", "2026-11-02T08:36:00+00:00"),
            _trade("SHORT", "CLOSE_TODAY", "1", "3050", "2026-11-02T10:12:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        assert projection.positions == ()
        assert projection.realized_pnl == Decimal("50")

    def test_cross_day_replay_rolls_unclosed_today_to_yesterday(self) -> None:
        now = datetime(2026, 11, 4, 12, 9, 51, tzinfo=UTC)
        trades = [
            _trade("LONG", "OPEN", "2", "3000", "2026-11-02T08:36:00+00:00"),
            _trade("SHORT", "CLOSE_TODAY", "1", "3050", "2026-11-02T10:12:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        position = projection.positions[0]
        assert position.quantity == Decimal("1")
        # 成交发生在更早交易日；重放到 11-04 时应显示为昨仓，而不是今仓
        assert position.today_quantity == Decimal("0")
        assert position.yesterday_quantity == Decimal("1")
        assert position.avg_price == Decimal("3000")
        assert projection.realized_pnl == Decimal("50")

    def test_cross_day_replay_rolls_at_21h_boundary(self) -> None:
        now = datetime(2026, 11, 1, 15, 0, tzinfo=UTC)  # CST 23:00，当前交易日 11-01 21:00
        trades = [
            # CST 11-01 10:00 / 11:00 → 交易日 10-31 21:00
            _trade("LONG", "OPEN", "2", "3000", "2026-11-01T02:00:00+00:00"),
            _trade("SHORT", "CLOSE_TODAY", "1", "3060", "2026-11-01T03:00:00+00:00"),
            # CST 11-01 22:00 → 新交易日 11-01 21:00：前一日 today 结转昨仓
            _trade("LONG", "OPEN", "1", "3100", "2026-11-01T14:00:00+00:00"),
        ]
        projection = project_trades(trades, now=now)
        position = projection.positions[0]
        assert position.quantity == Decimal("2")
        assert position.today_quantity == Decimal("1")
        assert position.yesterday_quantity == Decimal("1")
        assert position.avg_price == Decimal("3050")
        assert projection.realized_pnl == Decimal("60")

    def test_replay_of_retest3_history_has_no_phantom_position(self) -> None:
        """复现 retest3 现场：12 笔 11-01/11-02 成交在 11-04 重放后应为空仓。"""
        now = datetime(2026, 11, 4, 12, 9, 51, tzinfo=UTC)
        rows = [
            ("SHORT", "OPEN", "1", "3038", "2026-10-31T16:03:58+00:00", "rb2701"),
            ("LONG", "OPEN", "1", "3042", "2026-11-01T15:45:57+00:00", "rb2701"),
            ("LONG", "OPEN", "1", "2992", "2026-11-02T08:36:05+00:00", "rb2701"),
            ("SHORT", "CLOSE_TODAY", "1", "2994", "2026-11-02T10:12:11+00:00", "rb2701"),
            ("LONG", "OPEN", "1", "2996", "2026-11-02T11:27:27+00:00", "rb2701"),
            ("SHORT", "CLOSE_TODAY", "1", "2994", "2026-11-02T11:29:35+00:00", "rb2701"),
            ("LONG", "OPEN", "1", "2993", "2026-11-02T11:31:24+00:00", "rb2701"),
            ("SHORT", "CLOSE_TODAY", "1", "2992", "2026-11-02T11:31:26+00:00", "rb2701"),
            ("LONG", "OPEN", "1", "3044", "2026-11-02T15:35:22+00:00", "rb2701"),
            ("SHORT", "CLOSE", "1", "3042", "2026-11-02T15:38:33+00:00", "rb2701"),
            ("LONG", "OPEN", "1", "3184", "2026-11-02T15:46:26+00:00", "hc2701"),
            ("SHORT", "CLOSE", "1", "3184", "2026-11-02T15:47:18+00:00", "hc2701"),
        ]
        trades = [_trade(direction, offset, qty, price, ts, contract=contract)
                  for direction, offset, qty, price, ts, contract in rows]
        projection = project_trades(trades, now=now)
        assert projection.positions == ()


class TestTradePnl:
    """C06b：单笔成交盈亏（账号 FIFO 今昨配对；不可靠即未知，不猜 0）。"""

    @staticmethod
    def _fill(
        trade_pk: int,
        direction: str,
        offset: str,
        quantity: str,
        price: str,
        ts: str,
    ) -> dict[str, object]:
        data = _trade(direction, offset, quantity, price, ts)
        data["id"] = trade_pk
        return data

    def test_open_trade_is_not_applicable(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        result = trade_pnl(
            [self._fill(1, "LONG", "OPEN", "2", "3000", "2026-10-21T01:30:00+00:00")],
            1,
            now=now,
        )
        assert result.source == PNL_SOURCE_NOT_APPLICABLE
        assert result.pnl is None

    def test_close_long_profit_uses_fifo_cost(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            self._fill(1, "LONG", "OPEN", "2", "3000", "2026-10-21T01:30:00+00:00"),
            self._fill(2, "SHORT", "CLOSE", "1", "3010", "2026-10-21T02:00:00+00:00"),
        ]
        result = trade_pnl(trades, 2, now=now)
        assert result.source == PNL_SOURCE_FIFO
        assert result.pnl == Decimal("10")

    def test_close_short_profit_uses_fifo_cost(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            self._fill(1, "SHORT", "OPEN", "2", "3000", "2026-10-21T01:30:00+00:00"),
            self._fill(2, "LONG", "CLOSE", "1", "2980", "2026-10-21T02:00:00+00:00"),
        ]
        result = trade_pnl(trades, 2, now=now)
        assert result.source == PNL_SOURCE_FIFO
        assert result.pnl == Decimal("20")

    def test_close_today_without_today_bucket_is_unknown(self) -> None:
        """昨仓不可当作今仓配对：CLOSE_TODAY 无今仓 → 未知，不硬算。"""
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            self._fill(1, "LONG", "OPEN", "1", "3000", "2026-10-20T01:00:00+00:00"),
            self._fill(2, "SHORT", "CLOSE_TODAY", "1", "3050", "2026-10-21T02:00:00+00:00"),
        ]
        result = trade_pnl(trades, 2, now=now)
        assert result.source == PNL_SOURCE_UNKNOWN
        assert result.pnl is None

    def test_close_more_than_held_is_unknown(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            self._fill(1, "LONG", "OPEN", "1", "3000", "2026-10-21T01:30:00+00:00"),
            self._fill(2, "SHORT", "CLOSE", "2", "3050", "2026-10-21T02:00:00+00:00"),
        ]
        result = trade_pnl(trades, 2, now=now)
        assert result.source == PNL_SOURCE_UNKNOWN
        assert result.pnl is None

    def test_unknown_target_is_unknown(self) -> None:
        now = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
        trades = [
            self._fill(1, "LONG", "OPEN", "1", "3000", "2026-10-21T01:30:00+00:00"),
        ]
        result = trade_pnl(trades, 99, now=now)
        assert result.source == PNL_SOURCE_UNKNOWN
        assert result.pnl is None
