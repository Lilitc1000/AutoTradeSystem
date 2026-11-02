"""结算导入对账测试（M4-E-C）。"""

from datetime import UTC, datetime
from decimal import Decimal

from futures_trading.trading.application.settlement import (
    SettlementPosition,
    diff_positions,
    parse_ctp_settlement,
    parse_settlement_csv,
    should_snapshot,
)


def test_position_diff_uses_contract_direction() -> None:
    local = [
        {"contract": "rb2701", "direction": "LONG", "quantity": "2"},
        {"contract": "hc2701", "direction": "LONG", "quantity": "1"},
    ]
    imported = [
        SettlementPosition("rb2701", "LONG", Decimal("2")),
        SettlementPosition("hc2701", "LONG", Decimal("1")),
    ]
    assert diff_positions(local, imported) == ()


def test_position_diff_reports_missing_or_extra() -> None:
    local = [{"contract": "rb2701", "direction": "LONG", "quantity": "2"}]
    imported = [
        SettlementPosition("rb2701", "LONG", Decimal("2")),
        SettlementPosition("hc2701", "SHORT", Decimal("1")),
    ]
    diff = diff_positions(local, imported)
    assert len(diff) == 1
    assert "hc2701" in diff[0]


def test_parse_csv_and_snapshot_window() -> None:
    groups = parse_settlement_csv(
        "合约,方向,持仓量,均价,日期\nrb2701,LONG,2,3044,2026-11-03\n",
        default_source="simnow",
    )
    assert len(groups) == 1
    assert groups[0]["source"] == "simnow"
    assert groups[0]["positions"][0].contract == "rb2701"
    assert groups[0]["positions"][0].quantity == Decimal("2")
    assert should_snapshot(datetime(2026, 11, 3, 7, 5, tzinfo=UTC))  # 15:05 CST
    assert not should_snapshot(datetime(2026, 11, 3, 7, 4, tzinfo=UTC))


def test_parse_ctp_text_summary_and_position_table() -> None:
    text = """日期 Date：20261021
资金状况 Account Summary
客户权益 Client Equity：             1000000.00
可用资金 Fund Avail.：               900000.00
保证金占用 Margin Occupied：          100000.00
持仓明细 Position Detail
| 合约 | 买/卖 | 手数 | 开仓价 |
| Instrument | B/S | Lots | Open Price |
|rb2701|买|2|3044|
"""
    result = parse_ctp_settlement(text)
    assert result["equity"] == Decimal("1000000.00")
    assert result["cash"]["available"] == Decimal("900000.00")
    assert len(result["positions"]) == 1
    assert result["positions"][0].contract == "rb2701"
    assert result["positions"][0].direction == "LONG"
    assert result["positions"][0].quantity == Decimal("2")
