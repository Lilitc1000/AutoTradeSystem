"""实盘对账纯函数测试（M4-E A）。"""

from datetime import UTC, datetime
from decimal import Decimal

from futures_trading.trading.application.reconciliation import (
    BrokerOrder,
    BrokerPosition,
    broker_order,
    broker_position,
    broker_trade,
    reconcile,
)


def _local_pos(contract="rb2601", direction="LONG", qty="2", today="1", yesterday="1"):
    return {
        "contract": contract,
        "direction": direction,
        "quantity": qty,
        "today_quantity": today,
        "yesterday_quantity": yesterday,
    }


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


def test_orders_match_by_order_ref_suffix() -> None:
    local = [
        {"order_id": "inst-123456789012", "contract": "rb2601", "status": "SUBMITTED", "filled_quantity": "1"},
    ]
    broker = [BrokerOrder("123456789012", "rb2601", "SUBMITTED", Decimal("2"), Decimal("1"))]
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=local,
        broker_orders=broker,
        local_trades=[],
        broker_trades=[],
    )
    assert report.ok
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=[{**local[0], "filled_quantity": "0"}],
        broker_orders=broker,
        local_trades=[],
        broker_trades=[],
    )
    assert not report.ok
    assert "委托成交量不一致" in report.order_diffs[0]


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
    from futures_trading.trading.application.reconciliation import broker_position

    assert broker_position({"InstrumentID": "rb2701", "PosiDirection": "2"}).direction == "LONG"
    assert broker_position({"InstrumentID": "rb2701", "PosiDirection": "3"}).direction == "SHORT"
