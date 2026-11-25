"""Wave S2-B：结算单 CSV 导出构建（纯函数，无 DB/IO）。

覆盖 WS2-12/13/14：BOM、17 列固定中文表头、板块顺序、金额/数量/日期格式、
空值与负数、CSV 注入防护、空导出 fail-closed，以及旧行只有
``settlement_positions`` 时仅导出持仓板块。
"""

from __future__ import annotations

import csv
import io

import pytest

from futures_trading.trading.application.settlement_export import (
    CSV_HEADERS,
    SECTION_LABELS,
    SettlementExportEmptyError,
    build_detail_sections,
    build_settlement_csv,
    has_exportable_rows,
)
from futures_trading.trading.application.settlement_sections import (
    empty_sections,
    parse_ctp_sections,
)

FULL_TEXT = """日期 Date：20261103
资金状况 Account Summary
客户权益 Client Equity：             1000000.00
可用资金 Fund Avail.：               900000.00
出入金明细 Deposit & Withdrawal
| 日期 | 类型 | 金额 |
| 2026-11-02 | 入金 | 1000.00 |
| 2026-11-02 | @x | -123.45 |
成交明细 Trade Detail
| 日期 | 合约 | 方向 | 开平 | 数量 | 成交价 | 成交额 | 手续费 | 平仓盈亏 |
| 2026-11-03 | =cmd | 买 | 开仓 | 2 | 3044 | 608800 | 12.00 |  |
平仓明细 Close Detail
| 日期 | 合约 | 方向 | 数量 | 开仓价 | 成交价 | 平仓盈亏 |
| 2026-11-03 | hc2701 | 卖 | 1 | 3050 | 3040 | -100.00 |
持仓明细 Position Detail
| 合约 | 方向 | 手数 | 持仓均价 | 结算价 | 保证金 | 持仓盈亏 |
| rb2701 | 买 | 2 | 3044 | 3050 | 6090.00 | 120.00 |
持仓汇总 Position Summary
| 合约 | 方向 | 数量 | 持仓均价 | 结算价 | 保证金 | 持仓盈亏 |
| rb2701 | 多 | 2 | 3044 | 3050 | 6090 | 120 |
交割明细 Delivery
| 日期 | 合约 | 方向 | 数量 | 交割价 | 金额 |
| 2026-11-10 | rb2612 | 卖 | 1 | 3100 | 31000.00 |
"""


def _parsed_sections() -> dict[str, object]:
    return parse_ctp_sections(FULL_TEXT).sections


def _csv_rows(payload: bytes) -> list[list[str]]:
    text = payload.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text, newline="")))


def test_csv_has_bom_crlf_and_fixed_header() -> None:
    payload, count = build_settlement_csv(_parsed_sections())
    assert payload.startswith(b"\xef\xbb\xbf")
    raw = payload[3:].decode("utf-8")
    assert "\r\n" in raw
    assert raw.split("\r\n", 1)[0] == ",".join(CSV_HEADERS)
    rows = _csv_rows(payload)
    assert rows[0] == list(CSV_HEADERS)
    assert len(CSV_HEADERS) == 17
    assert all(len(row) == 17 for row in rows)
    assert count == len(rows) - 1


def test_sections_keep_fixed_order() -> None:
    rows = _csv_rows(build_settlement_csv(_parsed_sections())[0])
    seen: list[str] = []
    for row in rows[1:]:
        if not seen or seen[-1] != row[0]:
            seen.append(row[0])
    assert seen == [
        SECTION_LABELS[key]
        for key in (
            "funds",
            "cash_flows",
            "trades",
            "closes",
            "positions",
            "position_summary",
            "delivery",
        )
    ]


def test_value_formats_amounts_quantities_dates_and_enums() -> None:
    rows = _csv_rows(build_settlement_csv(_parsed_sections())[0])

    funds = next(row for row in rows[1:] if row[0] == "资金状况")
    # 板块/序号/日期/合约/方向/开平/.../项目/金额/备注
    assert funds[1] == "1"
    assert funds[2] == ""  # 资金板块无日期
    assert funds[14].startswith("客户权益")
    assert funds[15] == "1000000.00"

    trade = next(row for row in rows[1:] if row[0] == "成交明细")
    assert trade[2] == "2026-11-03"
    assert trade[7] == "3044"  # 价格去尾零
    assert trade[6] == "2"  # 数量去尾零
    assert trade[9] == "608800.00"  # 成交额 2 位
    assert trade[10] == "12.00"  # 手续费 2 位
    assert trade[11] == ""  # 空单元格不输出 --/null/NaN
    assert trade[4] == "买"
    assert trade[5] == "开仓"

    close = next(row for row in rows[1:] if row[0] == "平仓明细")
    assert close[4] == "卖"
    assert close[8] == "3050"  # 开仓价去尾零
    assert close[11] == "-100.00"  # 平仓盈亏 2 位，负数合法
    assert close[6] == "1"

    position = next(row for row in rows[1:] if row[0] == "持仓明细")
    assert position[8] == "3044"  # 持仓均价 → 开仓价
    assert position[12] == "3050"  # 结算价
    assert position[13] == "6090.00"  # 保证金 2 位

    summary = next(row for row in rows[1:] if row[0] == "持仓汇总")
    assert summary[6] == "2"
    assert summary[13] == "6090.00"

    delivery = next(row for row in rows[1:] if row[0] == "交割明细")
    assert delivery[2] == "2026-11-10"
    assert delivery[7] == "3100"
    assert delivery[15] == "31000.00"


def test_csv_injection_prefix_is_neutralized_but_numbers_untouched() -> None:
    payload = build_settlement_csv(_parsed_sections())[0]
    rows = _csv_rows(payload)
    trade = next(row for row in rows[1:] if row[0] == "成交明细")
    assert trade[3] == "'=cmd"
    cash = [row for row in rows[1:] if row[0] == "出入金"]
    assert cash[1][14] == "'@x"
    # 负数金额是数值列，不能被前置单引号。
    assert cash[1][15] == "-123.45"


def test_empty_or_unparsed_sections_fail_closed() -> None:
    with pytest.raises(SettlementExportEmptyError):
        build_settlement_csv(None)
    with pytest.raises(SettlementExportEmptyError):
        build_settlement_csv(empty_sections())
    unparsed = empty_sections()
    unparsed["trades"] = {
        "status": "unparsed",
        "reason": "header_unrecognized",
        "rows": None,
    }
    with pytest.raises(SettlementExportEmptyError):
        build_settlement_csv(unparsed)
    assert not has_exportable_rows(None)
    assert not has_exportable_rows(unparsed)


def test_legacy_row_derives_positions_only() -> None:
    sections, status, derived = build_detail_sections(
        sections=None,
        parse_status=None,
        stored_positions=[
            {
                "contract": "rb2701",
                "direction": "LONG",
                "quantity": "2",
                "avg_price": "3044",
            }
        ],
    )
    assert status == "legacy_missing"
    assert derived == "settlement_positions"
    assert sections is not None
    assert sections["positions"]["rows"][0]["contract"] == "rb2701"
    assert sections["positions"]["derived_from"] == "settlement_positions"
    assert sections["trades"] == {"status": "absent", "reason": None, "rows": None}
    assert has_exportable_rows(sections)

    payload, count = build_settlement_csv(sections)
    rows = _csv_rows(payload)
    assert count == 1
    assert [row[0] for row in rows[1:]] == ["持仓明细"]
    assert rows[1][3] == "rb2701"
    assert rows[1][4] == "买"
    assert rows[1][6] == "2"
    assert rows[1][8] == "3044"


def test_document_without_sections_derives_legacy_positions() -> None:
    sections, status, derived = build_detail_sections(
        sections=None,
        parse_status="raw_missing",
        stored_positions=[{"contract": "hc2701", "direction": "SHORT", "quantity": "1"}],
    )
    assert status == "raw_missing"
    assert derived == "settlement_positions"
    assert sections is not None

    none_sections, none_status, none_derived = build_detail_sections(
        sections=None, parse_status=None, stored_positions=None
    )
    assert none_sections is None
    assert none_status == "legacy_missing"
    assert none_derived is None
    assert not has_exportable_rows(none_sections)


def test_document_sections_take_precedence() -> None:
    sections, status, derived = build_detail_sections(
        sections={"version": 1, "funds": {"status": "absent", "reason": None, "items": None}},
        parse_status="snapshot_only",
        stored_positions=[{"contract": "rb2701", "direction": "LONG", "quantity": "2"}],
    )
    assert status == "snapshot_only"
    assert derived is None
    assert sections is not None
    assert "positions" not in sections
