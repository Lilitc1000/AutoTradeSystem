"""实盘对账纯函数测试（M4-E A）。"""

from datetime import UTC, datetime
from decimal import Decimal

from futures_trading.trading.application.execution.order_projection import RESERVATION_REASON
from futures_trading.trading.application.execution.reconciliation import (
    BrokerOrder,
    BrokerPosition,
    BrokerTrade,
    ReconciliationReport,
    broker_order,
    broker_position,
    broker_scope_totals,
    broker_trade,
    compare_orders,
    compare_trades,
    position_direction,
    reconcile,
    reconcile_failure_signature,
    reconcile_log_day,
    reconcile_trade_date,
    reconcile_warning_signature,
)
from tests.support.replay import BrokerEventReplay, BrokerOrderEvent, BrokerPositionEvent, BrokerTradeEvent


def _local_pos(contract="rb2601", direction="LONG", qty="2", today="1", yesterday="1"):
    return {
        "contract": contract,
        "direction": direction,
        "quantity": qty,
        "today_quantity": today,
        "yesterday_quantity": yesterday,
    }


def test_position_bucket_mismatch_is_warning_not_blocking() -> None:
    """B8：总持仓一致、今昨仓不一致 → ok=True + warning，不阻断报单。"""
    report = reconcile(
        local_positions=[_local_pos(qty="1", today="0", yesterday="1")],
        broker_positions=[
            BrokerPosition("rb2601", "LONG", Decimal("1"), Decimal("1"), Decimal("0"))
        ],
        local_orders=[],
        broker_orders=[],
        local_trades=[],
        broker_trades=[],
        checked_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert report.ok
    assert report.position_diffs == ()
    assert len(report.position_warnings) == 1
    assert "今昨仓不一致" in report.position_warnings[0]
    assert report.to_dict()["warnings"] == list(report.position_warnings)


def test_position_total_mismatch_still_blocks_even_if_buckets_match() -> None:
    """B8：总持仓不一致必须继续阻断，不能被今昨仓降级逻辑吞掉。"""
    report = reconcile(
        local_positions=[_local_pos(qty="2", today="1", yesterday="1")],
        broker_positions=[
            BrokerPosition("rb2601", "LONG", Decimal("1"), Decimal("1"), Decimal("0"))
        ],
        local_orders=[],
        broker_orders=[],
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert len(report.position_diffs) == 1
    assert "持仓不一致" in report.position_diffs[0]
    assert report.position_warnings == ()


def test_positions_match_and_mismatch() -> None:
    broker = [
        BrokerPosition("rb2601", "LONG", Decimal("2"), Decimal("1"), Decimal("1")),
    ]
    report = reconcile(
        local_positions=[_local_pos()],
        broker_positions=broker,
        local_orders=[],
        broker_orders=[],
        local_trades=[],
        broker_trades=[],
        checked_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert report.ok
    report = reconcile(
        local_positions=[_local_pos(qty="3")],
        broker_positions=broker,
        local_orders=[],
        broker_orders=[],
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert "持仓不一致" in report.position_diffs[0]


def _local_order(order_id: str, ref: str, front: int = 1, session: int = 2, filled: str = "1"):
    return {
        "order_id": order_id,
        "contract": "rb2601",
        "status": "SUBMITTED",
        "quantity": "2",
        "filled_quantity": filled,
        "order_ref": ref,
        "front_id": front,
        "session_id": session,
    }


def test_idempotency_reservation_without_order_ref_is_skipped() -> None:
    """F-82：占位行（PENDING/无 OrderRef/占位标记）不得阻断账号对账。"""
    local = {
        "order_id": "i1-key",
        "contract": "rb2701",
        "status": "PENDING",
        "quantity": "3",
        "filled_quantity": "0",
        "order_ref": None,
        "front_id": None,
        "session_id": None,
        "reject_reason": RESERVATION_REASON,
    }
    assert compare_orders([local], []) == ()
    # 非占位行缺 OrderRef 仍必须报错（既有 P0 不放松）
    broken = {**local, "reject_reason": None}
    assert any("缺 OrderRef" in diff for diff in compare_orders([broken], []))
    # 占位行一旦拿到 OrderRef，就必须按三件套正常核对（不能继续跳过）
    submitted = {**local, "order_ref": "101", "front_id": 1, "session_id": 2}
    assert any(
        "柜台不存在" in diff for diff in compare_orders([submitted], [])
    )


def test_orders_match_by_three_tuple() -> None:
    broker = [BrokerOrder("101", "rb2601", "SUBMITTED", Decimal("2"), Decimal("1"), 1, 2)]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[_local_order("inst-abc", "101")],
        broker_orders=broker,
        local_trades=[],
        broker_trades=[],
    )
    assert report.ok
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[_local_order("inst-abc", "101", filled="0")],
        broker_orders=broker,
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert "委托成交量不一致" in report.order_diffs[0]


def test_order_quantity_mismatch_is_reported() -> None:
    """P1-1：委托量必须比较柜台 VolumeTotalOriginal，不一致报 diff。"""
    broker = [BrokerOrder("101", "rb2601", "SUBMITTED", Decimal("2"), Decimal("1"), 1, 2)]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[{**_local_order("inst-abc", "101"), "quantity": "3"}],
        broker_orders=broker,
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert any("委托数量不一致" in diff for diff in report.order_diffs)


def test_overfilled_local_order_is_reported_by_reconciliation() -> None:
    """P0-4：本地 quantity=2/trades 累计 3 时保持 PARTIAL，对账报成交量差异。"""
    broker = [BrokerOrder("101", "rb2601", "PARTIAL", Decimal("2"), Decimal("3"), 1, 2)]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        # refresh_order_fill 超量后：quantity 仍 2、filled 被限制在 2、状态 PARTIAL
        local_orders=[{**_local_order("inst-abc", "101", filled="2"), "status": "PARTIAL"}],
        broker_orders=broker,
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert any("委托成交量不一致" in diff for diff in report.order_diffs)


def test_orders_same_order_id_tail_but_different_ref_no_cross_match() -> None:
    """两个 order_id 后 12 位相同、OrderRef 不同：按三件套匹配，不得串单。"""
    local = [
        _local_order("inst-Aabcdefghijkl", "101"),
        _local_order("inst-Babcdefghijkl", "102"),
    ]
    broker = [
        BrokerOrder("101", "rb2601", "SUBMITTED", Decimal("2"), Decimal("1"), 1, 2),
        BrokerOrder("102", "rb2601", "SUBMITTED", Decimal("2"), Decimal("1"), 1, 2),
    ]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=local,
        broker_orders=broker,
        local_trades=[],
        broker_trades=[],
    )
    assert report.ok
    # 若只剩 ref=102 的柜台单，ref=101 的本地单必须明确报不存在，而不是按尾号错配
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[local[0]],
        broker_orders=[broker[1]],
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert "OrderRef=101" in report.order_diffs[0]
    assert "OrderRef=102" in report.order_diffs[1]


def test_local_order_missing_order_ref_is_reported() -> None:
    local = [
        {"order_id": "inst-123456789012", "contract": "rb2601", "status": "SUBMITTED", "filled_quantity": "1"},
    ]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=local,
        broker_orders=[],
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert "本地订单缺 OrderRef" in report.order_diffs[0]


def test_local_order_missing_front_session_is_reported() -> None:
    local = [{**_local_order("inst-abc", "101"), "front_id": None}]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=local,
        broker_orders=[],
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert "缺 FrontID/SessionID" in report.order_diffs[0]


def test_trade_aggregate_and_ctp_payload_mapping() -> None:
    payload = {
        "InstrumentID": "rb2601",
        "Direction": "0",
        "OffsetFlag": "0",
        "TradeID": "t1",
        "OrderRef": "1",
        "Volume": "2",
    }
    trade = broker_trade(payload)
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[],
        broker_orders=[],
        local_trades=[
            {"contract": "rb2601", "direction": "LONG", "offset": "OPEN", "quantity": "2"},
        ],
        broker_trades=[trade],
    )
    assert report.ok
    assert broker_position({"InstrumentID": "rb2601", "Direction": "0", "Position": "2"}).direction == "LONG"
    assert broker_order({"OrderRef": "1", "InstrumentID": "rb2601"}, "SUBMITTED").order_ref == "1"


def test_broker_position_direction_uses_posi_direction() -> None:
    from futures_trading.trading.application.execution.reconciliation import broker_position

    assert broker_position({"InstrumentID": "rb2701", "PosiDirection": "2"}).direction == "LONG"
    assert broker_position({"InstrumentID": "rb2701", "PosiDirection": "3"}).direction == "SHORT"


# ---- P0-3：对账成交按柜台交易日（7x24 虚拟交易日） ----


def test_reconcile_trade_date_prefers_account_trading_day() -> None:
    """331 事故：成交快照残留 11-10 成交时，口径必须取资金快照 TradingDay。"""
    snapshot = {"trading_day": "20261111"}
    rows = [{"InstrumentID": "sc2612", "TradeDate": "20261110"}]
    assert reconcile_trade_date(snapshot, rows) == "20261111"


def test_reconcile_trade_date_falls_back_to_snapshot_trade_date() -> None:
    """资金快照缺 TradingDay（旧 worker）时回退成交快照，不能凭空缩小范围。"""
    assert (
        reconcile_trade_date({}, [{"TradeDate": "20261110"}]) == "20261110"
    )
    assert reconcile_trade_date({}, []) is None


def _local_trade(
    *,
    trade_date: str | None = "20261102",
    ts: str = "2026-11-02T08:36:05+00:00",
    quantity: str = "1",
) -> dict[str, str | None]:
    return {
        "contract": "rb2701",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": quantity,
        "trade_date": trade_date,
        "ts": ts,
    }


def test_broker_trade_parses_trade_date() -> None:
    trade = broker_trade(
        {
            "TradeID": "388",
            "OrderRef": "780751196",
            "InstrumentID": "rb2701",
            "Direction": "0",
            "OffsetFlag": "0",
            "Volume": "1",
            "TradeDate": "20261102",
        }
    )
    assert trade.trade_date == "20261102"


def test_trades_match_by_broker_trade_date_not_natural_day() -> None:
    """柜台 TradeDate=20261102、本地 trade_date=20261102 → 必须匹配。

    W1-02/07/08 根因：本地 ts 自然日早于当前自然日，旧逻辑按 ``now()``
    过滤为 0，trade_diffs 永久非空。
    """
    broker = [
        BrokerTrade(
            "388", "780751196", "rb2701", "LONG", "OPEN", Decimal("1"), "20261102"
        )
    ]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[],
        broker_orders=[],
        local_trades=[_local_trade()],
        broker_trades=broker,
        trade_date="20261102",
    )
    assert report.ok
    assert report.trade_diffs == ()


def test_local_trade_date_empty_falls_back_to_trading_day_start() -> None:
    """本地 trade_date 为空时回退交易日起点（20261102 → 20261101 21:00 CST）。"""
    broker = [
        BrokerTrade(
            "388", "780751196", "rb2701", "LONG", "OPEN", Decimal("1"), "20261102"
        )
    ]
    # 北京 2026-11-02 10:00（UTC 02:00）属于交易日 20261102
    ok_report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[],
        broker_orders=[],
        local_trades=[_local_trade(trade_date=None, ts="2026-11-02T02:00:00+00:00")],
        broker_trades=broker,
        trade_date="20261102",
    )
    assert ok_report.ok
    # 北京 2026-11-01 20:59（UTC 12:59）早于交易日 20261102 起点 21:00
    old_report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[],
        broker_orders=[],
        local_trades=[_local_trade(trade_date=None, ts="2026-11-01T12:59:00+00:00")],
        broker_trades=broker,
        trade_date="20261102",
    )
    assert not old_report.ok
    assert "成交数量不一致" in old_report.trade_diffs[0]


def test_broker_trade_date_filters_local_trades_of_other_days() -> None:
    """柜台交易日 20261102 时，本地 20261103 的成交不能混入本次对账。"""
    broker = [
        BrokerTrade(
            "388", "780751196", "rb2701", "LONG", "OPEN", Decimal("1"), "20261102"
        )
    ]
    diffs = compare_trades(
        [
            _local_trade(trade_date="20261103", ts="2026-11-03T02:00:00+00:00"),
        ],
        broker,
        trade_date="20261102",
    )
    assert len(diffs) == 1
    assert "本地=0" in diffs[0]


def test_empty_broker_trade_date_keeps_legacy_unfiltered_behavior() -> None:
    """柜台 TradeDate 为空时调用方回退自然日过滤；纯函数不额外过滤。"""
    local = [
        _local_trade(trade_date="20261102", ts="2026-11-02T02:00:00+00:00"),
        _local_trade(trade_date="20261103", ts="2026-11-03T02:00:00+00:00"),
    ]
    broker = [
        BrokerTrade(
            "388", "780751196", "rb2701", "LONG", "OPEN", Decimal("2"), None
        )
    ]
    assert compare_trades(local, broker) == ()


def test_previous_day_snapshot_trades_cannot_block_current_day() -> None:
    """331 复现：当前交易日 20261111，柜台成交快照残留 20261110 的成交。

    成交快照的 TradeDate 只是单笔所属日；若拿它当对账口径，本地 11-10
    日盘的 IF/rb 成交会被一起纳入，而柜台快照不返回它们 → 永久 diff。
    按资金快照 TradingDay=20261111 过滤后两侧都为空，成交对账必须通过。
    """
    broker = [
        BrokerTrade(
            "199", "13218", "sc2612", "LONG", "OPEN", Decimal("1"), "20261110"
        )
    ]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[],
        broker_orders=[],
        local_trades=[
            _local_trade(trade_date="20261110", ts="2026-11-10T05:35:15+00:00"),
            _local_trade(trade_date="20261110", ts="2026-11-10T13:05:14+00:00"),
        ],
        broker_trades=broker,
        trade_date="20261111",
    )
    assert report.ok
    assert report.trade_diffs == ()


def test_current_trading_day_night_session_trade_matches() -> None:
    """当交易日夜盘（北京 11-10 21:05，归属 20261111）必须计入且能匹配。"""
    broker = [
        BrokerTrade(
            "199", "13218", "rb2701", "LONG", "OPEN", Decimal("1"), "20261111"
        )
    ]
    diffs = compare_trades(
        [_local_trade(trade_date="20261111", ts="2026-11-10T13:05:14+00:00")],
        broker,
        trade_date="20261111",
    )
    assert diffs == ()


def test_null_trade_date_cross_day_night_session_uses_day_start_boundary() -> None:
    """trade_date NULL 时按交易日起点（前一日 21:00）判定跨日夜盘归属。"""
    broker = [
        BrokerTrade(
            "199", "13218", "rb2701", "LONG", "OPEN", Decimal("1"), "20261111"
        )
    ]
    # 北京 11-10 21:00 整 = 20261111 交易日起点 → 计入
    inside = compare_trades(
        [_local_trade(trade_date=None, ts="2026-11-10T13:00:00+00:00")],
        broker,
        trade_date="20261111",
    )
    assert inside == ()
    # 北京 11-10 20:59 早于起点 1 分钟 → 不属于 20261111，不能计入
    outside = compare_trades(
        [_local_trade(trade_date=None, ts="2026-11-10T12:59:00+00:00")],
        broker,
        trade_date="20261111",
    )
    assert len(outside) == 1
    assert "本地=0" in outside[0]


def test_history_trade_date_not_swept_into_current_day() -> None:
    """历史交易日成交（本地/柜台同为 20261110）不能混入 20261111 对账。"""
    broker = [
        BrokerTrade(
            "215510", "215510", "rb2701", "LONG", "OPEN", Decimal("1"), "20261110"
        )
    ]
    diffs = compare_trades(
        [_local_trade(trade_date="20261110", ts="2026-11-10T05:35:15+00:00")],
        broker,
        trade_date="20261111",
    )
    assert diffs == ()


def test_marked_legacy_duplicate_rows_do_not_block_order_reconcile() -> None:
    """P0-4：已标记 legacy_duplicate 的遗留重复行不阻断活动委托对账。"""
    local = [
        {
            "order_id": "manual-old",
            "contract": "rb2701",
            "status": "PARTIAL",
            "quantity": "1",
            "filled_quantity": "1",
            "order_ref": None,
            "front_id": None,
            "session_id": None,
            "reject_reason": "legacy_duplicate",
        }
    ]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=local,
        broker_orders=[],
        local_trades=[],
        broker_trades=[],
    )
    assert report.ok


def test_active_local_order_with_broker_raw_status_5_has_no_order_diff() -> None:
    """B7：本地活动委托 + 柜台原始 OrderStatus=5（撤单终态）不报状态差异。"""
    local = _local_order("manual-active", "794339301", front=1, session=555763164, filled="0")
    broker = BrokerOrder(
        "794339301",
        "rb2601",
        "CANCELLED",
        Decimal("2"),
        Decimal("0"),
        1,
        555763164,
        raw_status="5",
    )
    assert compare_orders([local], [broker]) == ()
    # 柜台原始状态不是 5 时仍必须报状态差异（不能借 B7 吞掉真实差异）
    broker_filled = BrokerOrder(
        "794339301",
        "rb2601",
        "FILLED",
        Decimal("2"),
        Decimal("0"),
        1,
        555763164,
        raw_status="0",
    )
    assert any("委托状态不一致" in diff for diff in compare_orders([local], [broker_filled]))


def test_locally_cancelled_order_is_consistent_with_broker_raw_status_5() -> None:
    """B7：本地已撤 + 柜台原始 OrderStatus=5（SimNow 撤单终态）不算活动委托差异。"""
    local = {
        **_local_order("manual-cancelled", "794339301", front=1, session=555763164, filled="0"),
        "status": "CANCELLED",
    }
    broker = BrokerOrder(
        "794339301",
        "rb2601",
        "SUBMITTED",  # mapping 对 5 的保守状态
        Decimal("2"),
        Decimal("0"),
        1,
        555763164,
        raw_status="5",
    )
    assert compare_orders([local], [broker]) == ()
    # 柜台原始状态若是 3（未成交过渡/不在队列），仍必须报本地不存在
    assert compare_orders(
        [local],
        [
            BrokerOrder(
                "794339301",
                "rb2601",
                "SUBMITTED",
                Decimal("2"),
                Decimal("0"),
                1,
                555763164,
                raw_status="3",
            )
        ],
    ) == ("柜台活动委托本地不存在 FrontID=1 SessionID=555763164 OrderRef=794339301 rb2601",)


def test_broker_event_replay_surfaces_late_fill_after_reconnect() -> None:
    """G-04B：断线期间柜台成交、重连补拉后对账必须发现本地投影缺失。

    基线事件双侧一致 → ``ok``；``reconnect(catch_up_trades=...)`` 只把补拉
    成交放进柜台侧，本地仍缺这笔成交 → 对账只能报成交差异，不能误报持仓/
    委托差异，也不能把补拉事件自动写成本地投影（不掩盖业务缺口）。
    """
    replay = BrokerEventReplay(
        orders=[
            BrokerOrderEvent(
                order_ref="1001",
                contract="rb2601",
                quantity="2",
                filled="1",
                local_status="SUBMITTED",
            )
        ],
        trades=[
            BrokerTradeEvent(
                trade_id="T1",
                order_ref="1001",
                contract="rb2601",
                quantity="1",
                trade_date="20261102",
            )
        ],
        positions=[
            BrokerPositionEvent("rb2601", "LONG", "2", today="1", yesterday="1")
        ],
    )

    baseline = reconcile(
        local_positions=replay.local_positions(),
        broker_positions=replay.broker_positions(),
        local_orders=replay.local_orders(),
        broker_orders=replay.broker_orders(),
        local_trades=replay.local_trades(),
        broker_trades=replay.broker_trades(),
        trade_date="20261102",
    )
    assert baseline.ok

    replay.disconnect()
    replay.reconnect(
        catch_up_trades=[
            BrokerTradeEvent(
                trade_id="T2",
                order_ref="1001",
                contract="rb2601",
                quantity="1",
                trade_date="20261102",
            )
        ]
    )
    after_reconnect = reconcile(
        local_positions=replay.local_positions(),
        broker_positions=replay.broker_positions(),
        local_orders=replay.local_orders(),
        broker_orders=replay.broker_orders(),
        local_trades=replay.local_trades(),
        broker_trades=replay.broker_trades(),
        trade_date="20261102",
    )
    assert not after_reconnect.ok
    assert after_reconnect.position_diffs == ()
    assert after_reconnect.order_diffs == ()
    assert any("成交数量不一致" in diff for diff in after_reconnect.trade_diffs)


# ---- G-01-E2-1：对账纯函数下沉后的 application 覆盖 ----


def test_position_direction_defaults_long_and_maps_short() -> None:
    assert position_direction({}) == "LONG"
    assert position_direction({"PosiDirection": "2"}) == "LONG"
    assert position_direction({"PosiDirection": "3"}) == "SHORT"
    assert position_direction({"Direction": "SELL"}) == "SHORT"


def test_broker_scope_totals_sums_by_contract_and_direction() -> None:
    """同合约同方向多行累加；空合约跳过；方向为 0 也保留（含 0）。"""
    totals = broker_scope_totals(
        [
            {"InstrumentID": "rb2701", "PosiDirection": "2", "Position": "2"},
            {"InstrumentID": "RB2701", "PosiDirection": "2", "Position": "1"},
            {"InstrumentID": "rb2701", "PosiDirection": "3", "Position": "0"},
            {"InstrumentID": "", "PosiDirection": "2", "Position": "9"},
        ]
    )
    assert totals == {
        ("rb2701", "LONG"): Decimal("3"),
        ("rb2701", "SHORT"): Decimal("0"),
    }


def test_reconcile_log_day_prefers_trading_day_else_beijing_date() -> None:
    assert reconcile_log_day(" 20261111 ") == "20261111"
    assert len(reconcile_log_day(None)) == 8


def test_reconcile_signatures_only_track_diffs_and_warnings() -> None:
    report = ReconciliationReport(
        checked_at=datetime(2026, 1, 1, tzinfo=UTC),
        position_diffs=("b", "a"),
        order_diffs=("d",),
        trade_diffs=(),
        position_warnings=("w2", "w1"),
    )
    assert reconcile_failure_signature(report) == "position=a|b order=d trade="
    assert reconcile_warning_signature(report) == "w1|w2"
