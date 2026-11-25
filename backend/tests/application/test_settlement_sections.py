"""结算单板块解析与 document 事务（Wave S2-A；WS2-02～07、19）。

覆盖：

- 七板块解析（资金/出入金/成交/平仓/持仓/汇总/交割）；
- 三态 ``parsed/unparsed/absent`` 与有限 reason，空 rows 只在明确 0 条时出现；
- 数字/日期非法行丢弃并写 ``parse_warnings``，不写 0 伪造；
- 原文超限 fail-closed（2 MiB / 20000 行）；
- document 与结算行同事务：写 document 失败整单回滚；
- 幂等覆盖 + ``raw_sha256`` 相同复用 sections；
- 快照/JSON 最小 sections 与 ``snapshot_only/raw_missing``。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application import settlement as settlement_module
from futures_trading.trading.application.settlement import (
    SettlementPosition,
    build_document,
)
from futures_trading.trading.application.settlement_export import (
    build_settlement_csv,
    has_exportable_rows,
)
from futures_trading.trading.application.settlement_sections import (
    MAX_RAW_BYTES,
    MAX_RAW_LINES,
    SECTION_KEYS,
    SettlementDocumentInput,
    SettlementTooLargeError,
    parse_ctp_sections,
)
from futures_trading.trading.infrastructure.persistence import models

SAMPLE_CTP = """日期 Date：20261021
资金状况 Account Summary
客户权益 Client Equity：             1000000.00
期末结存 Balance C/F：               1000000.00
可用资金 Fund Avail.：               900000.00
保证金占用 Margin Occupied：          100000.00
手续费 Commission：                   12.00
出入金明细 Deposit & Withdrawal
| 日期 | 类型 | 金额 |
| Date | Type | Amount |
|2026-10-20|入金|5000.00|
成交明细 Trade Detail
| 日期 | 合约 | 方向 | 开平 | 数量 | 价格 | 成交额 | 手续费 | 平仓盈亏 |
| Date | Contract | Direction | Offset | Quantity | Price | Amount | Fee | Close P/L |
|2026-10-21|rb2701|买|开仓|2|3044|608800.00|12.00||
平仓明细 Close Detail
| 日期 | 合约 | 方向 | 数量 | 开仓价 | 成交价 | 平仓盈亏 |
| Date | Contract | Direction | Quantity | Open Price | Price | Close P/L |
|2026-10-21|hc2701|卖|1|3500|3550|50.00|
持仓明细 Position Detail
| 合约 | 方向 | 数量 | 持仓均价 | 结算价 | 保证金 | 持仓盈亏 |
|rb2701|多|2|3044|3050|6090.00|120.00|
持仓汇总 Position Summary
| 合约 | 方向 | 数量 | 持仓均价 | 结算价 | 保证金 | 持仓盈亏 |
|rb2701|多|2|3044|3050|6090.00|120.00|
交割明细 Delivery
| 日期 | 合约 | 方向 | 数量 | 价格 | 金额 |
|2026-10-21|rb2610|卖|1|3000|30000.00|
客户信息
客户号：123456
姓名：张三
"""

# 英文 CTP 风格结算单：资金段混入 Client ID / Account No / Client Name /
# Bank Account / ID Card，合法资金项与持仓必须保留，PII 一律不落 sections/CSV。
ENGLISH_CTP = """Date：20261103
Account Summary
Client Equity：1000000.00
Available：900000.00
Client ID：123456
Account No：12345678
Client Name：JOHN DOE
Bank Account：6222020200112233445
ID Card：110101199001011234
Position Detail
| Contract | B/S | Lots | Open Price | Settle Price | Margin | Position P/L |
|rb2701|Buy|2|3044|3050|6090.00|120.00|
"""


# 真实中信版式的合成脱敏 fixture：标题行带资金账号冒号、资金行一行两组、
# 出入金表头含汇率/资金账号/说明等未知列。账号/备注均为占位串，不含真实 PII。
REAL_STYLE_CTP = """日期 Date：20261124
        资金状况   资金账号：0000000000  币种：人民币  Account Summary AccountID：00000000
期初结存 Balance B/F： 0.00  基础保证金 Initial Margin： 10.00
客户权益 Client Equity： 0.00  可用资金 Fund Avail.： 0.00
保证金占用 Margin Occupied： 10.00  手续费 Commission： 0.00
出入金 Deposit & Withdrawal： 0.00  平仓盈亏 Realized P/L： 0.00
持仓盈亏 Position P/L： 0.00  风险度 Risk Ratio： 5.00%
出入金明细 Deposit & Withdrawal
|发生日期|出入金类型|入金|出金|汇率|资金账号|说明|
|2026-11-24|入金|1000.00||1.0000|0000000000|入金备注占位|
|2026-11-24|出金||500.00|1.0000|0000000000|出金备注占位|
"""


def test_real_style_funds_multi_group_and_wide_cash_flow_header() -> None:
    """真实版式：标题含冒号、资金每行多组、出入金表头含未知列。"""
    result = parse_ctp_sections(REAL_STYLE_CTP)
    sections = result.sections

    assert result.parse_status == "parsed"
    assert sections["funds"]["status"] == "parsed"
    funds = {item["key"]: item["value"] for item in sections["funds"]["items"]}
    assert funds == {
        "margin": "10.00",
        "equity": "0.00",
        "available": "0.00",
        "commission": "0.00",
        "deposit_withdraw": "0.00",
        "close_pnl": "0.00",
        "position_pnl": "0.00",
        "risk_ratio": "0.05",
    }
    # 期初结存不得映射 balance；未知/账号字段不得落库。
    assert "balance" not in funds

    assert sections["cash_flows"]["status"] == "parsed"
    assert sections["cash_flows"]["rows"] == [
        {"date": "2026-11-24", "type": "入金", "amount": "1000.00"},
        {"date": "2026-11-24", "type": "出金", "amount": "500.00"},
    ]
    assert has_exportable_rows(sections) is True

    dumped = json.dumps(sections, ensure_ascii=False)
    assert "0000000000" not in dumped
    assert "入金备注占位" not in dumped
    assert "出金备注占位" not in dumped


def test_duplicate_fund_aliases_choose_canonical_item() -> None:
    """保证金/权益/手续费重复命中时取规范主项，不取基础/交割/市值子项。"""
    text = """资金状况
客户权益 Client Equity： 100.00  市值权益 Market Value(equity)： 200.00
基础保证金 Initial Margin： 20.00  保证金占用 Margin Occupied： 10.00
手 续 费 Commission： 1.00  交割手续费 Delivery Fee： 2.00
"""
    funds = {
        item["key"]: item["value"]
        for item in parse_ctp_sections(text).sections["funds"]["items"]
    }
    assert funds == {"equity": "100.00", "margin": "10.00", "commission": "1.00"}


def test_repeated_section_title_keeps_parsed_rows() -> None:
    """真实单明细后重复出现“出入金”标题（后接备注自由文本）不得覆盖已解析行。"""
    text = """出入金明细 Deposit & Withdrawal
|发生日期|出入金类型|入金|出金|汇率|资金账号|说明|
|2026-11-24|入金|1000.00||1.0000|0000000000|备注占位|
出入金 Deposit & Withdrawal
备注自由文本
"""
    result = parse_ctp_sections(text)
    assert result.sections["cash_flows"] == {
        "status": "parsed",
        "reason": None,
        "rows": [{"date": "2026-11-24", "type": "入金", "amount": "1000.00"}],
    }
    assert result.parse_status == "parsed"


def test_parses_all_seven_sections_with_fixed_enums() -> None:
    result = parse_ctp_sections(SAMPLE_CTP)
    sections = result.sections

    assert result.parse_status == "parsed"
    assert sections["version"] == 1
    assert [sections[key]["status"] for key in SECTION_KEYS] == ["parsed"] * 7

    funds = {item["key"]: item for item in sections["funds"]["items"]}
    assert funds["equity"]["value"] == "1000000.00"
    assert funds["balance"]["value"] == "1000000.00"
    assert funds["available"]["value"] == "900000.00"
    assert funds["margin"]["value"] == "100000.00"
    assert funds["commission"]["value"] == "12.00"

    flow = sections["cash_flows"]["rows"][0]
    assert flow == {"date": "2026-10-20", "type": "入金", "amount": "5000.00"}

    trade = sections["trades"]["rows"][0]
    assert trade == {
        "date": "2026-10-21",
        "contract": "rb2701",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": "2",
        "price": "3044",
        "amount": "608800.00",
        "fee": "12.00",
        "close_pnl": None,
    }

    close = sections["closes"]["rows"][0]
    assert close["direction"] == "SHORT"
    assert close["open_price"] == "3500"
    assert close["price"] == "3550"
    assert close["close_pnl"] == "50.00"

    position = sections["positions"]["rows"][0]
    assert position["direction"] == "LONG"
    assert position["avg_price"] == "3044"
    assert position["settle_price"] == "3050"
    assert position["margin"] == "6090.00"
    assert position["position_pnl"] == "120.00"

    summary = sections["position_summary"]["rows"][0]
    assert summary["contract"] == "rb2701"
    assert summary["quantity"] == "2"

    delivery = sections["delivery"]["rows"][0]
    assert delivery == {
        "date": "2026-10-21",
        "contract": "rb2610",
        "direction": "SHORT",
        "quantity": "1",
        "price": "3000",
        "amount": "30000.00",
    }

    # PII 最小化：资金项/未知板块不落客户号、姓名。
    dumped = json.dumps(sections, ensure_ascii=False)
    assert "123456" not in dumped
    assert "张三" not in dumped
    # 未知板块只记录 unparsed warning，不展开原文。
    unknown = [item for item in result.warnings if item["reason"] == "unknown_section"]
    assert unknown and "title" not in unknown[0]


def test_english_pii_not_stored_in_sections_or_csv() -> None:
    """英文结算单的客户号/账号/姓名/银行账号/身份证不得进入 sections 或 CSV。"""
    result = parse_ctp_sections(ENGLISH_CTP)
    sections = result.sections
    secrets = (
        "123456",
        "12345678",
        "JOHN DOE",
        "6222020200112233445",
        "110101199001011234",
    )

    dumped = json.dumps(sections, ensure_ascii=False)
    for secret in secrets:
        assert secret not in dumped

    # 合法资金项仍保留；未知/敏感资金项不落库。
    funds = {item["key"]: item["value"] for item in sections["funds"]["items"]}
    assert funds == {"equity": "1000000.00", "available": "900000.00"}
    assert all(item["key"] for item in sections["funds"]["items"])
    assert sections["positions"]["rows"][0]["contract"] == "rb2701"

    csv_bytes, _ = build_settlement_csv(sections)
    csv_text = csv_bytes.decode("utf-8-sig")
    for secret in secrets:
        assert secret not in csv_text
    assert "Client Equity" in csv_text
    assert "rb2701" in csv_text


def test_unknown_free_text_fund_item_is_dropped() -> None:
    """无法映射规范 key 的未知自由文本资金项不落值，避免 PII 旁路。"""
    text = """资金状况 Account Summary
客户权益 Client Equity：             1000000.00
Mystery Field：                       987654321
备注：                               135792468
"""
    sections = parse_ctp_sections(text).sections
    funds = {item["key"]: item["value"] for item in sections["funds"]["items"]}
    assert funds == {"equity": "1000000.00"}
    dumped = json.dumps(sections, ensure_ascii=False)
    assert "987654321" not in dumped
    assert "135792468" not in dumped
    assert "Mystery Field" not in dumped


def test_balance_uses_closing_not_opening() -> None:
    """期初结存不得映射为 balance；现金摘要优先期末结存。"""
    text = """资金状况 Account Summary
期初结存 Balance B/F：               900000.00
期末结存 Balance C/F：               1000000.00
客户权益 Client Equity：             1000000.00
"""
    sections = parse_ctp_sections(text).sections
    funds = {item["key"]: item for item in sections["funds"]["items"]}
    assert "期末结存" in funds["balance"]["label"]
    assert funds["balance"]["value"] == "1000000.00"
    assert funds["equity"]["value"] == "1000000.00"


def test_positions_accepts_chinese_only_headers() -> None:
    """中文单语表头：开仓价/今结算等别名映射到固定字段。"""
    text = """持仓明细
| 合约 | 买/卖 | 手数 | 开仓价 | 今结算 | 保证金 | 持仓盈亏 |
|rb2701|多|2|3044|3050|6090.00|120.00|
"""
    sections = parse_ctp_sections(text).sections
    assert sections["positions"] == {
        "status": "parsed",
        "reason": None,
        "rows": [
            {
                "contract": "rb2701",
                "direction": "LONG",
                "quantity": "2",
                "avg_price": "3044",
                "settle_price": "3050",
                "margin": "6090.00",
                "position_pnl": "120.00",
            }
        ],
    }


def test_unknown_section_warning_has_no_raw_title() -> None:
    """未知板块 parse_warnings 不回传原始标题自由文本（防 PII 旁路）。"""
    text = """成交明细 Trade Detail
| 日期 | 合约 | 方向 | 数量 | 价格 |
|2026-10-21|rb2701|买|1|3044|
额外明细
"""
    result = parse_ctp_sections(text)
    unknown = [item for item in result.warnings if item["reason"] == "unknown_section"]
    assert unknown == [
        {
            "section": "unknown",
            "status": "unparsed",
            "line": 4,
            "reason": "unknown_section",
        }
    ]


def test_three_states_and_reasons() -> None:
    text = """资金状况 Account Summary
客户权益 Client Equity：             1000000.00
持仓明细 Position Detail
| 合约 | 方向 | 数量 |
|rb2701|多|2|
成交明细 Trade Detail
| 未知列 | 另一列 |
|a|b|
"""
    result = parse_ctp_sections(text)
    sections = result.sections
    assert sections["funds"]["status"] == "parsed"
    assert sections["positions"]["status"] == "parsed"
    assert sections["trades"] == {
        "status": "unparsed",
        "reason": "header_unrecognized",
        "rows": None,
    }
    assert sections["cash_flows"]["status"] == "absent"
    assert sections["closes"]["status"] == "absent"
    assert result.parse_status == "partial"


def test_explicit_zero_rows_are_parsed_empty_not_failure() -> None:
    text = """成交明细 Trade Detail
| 日期 | 合约 | 方向 | 数量 | 价格 |
共 0 条
"""
    result = parse_ctp_sections(text)
    assert result.sections["trades"] == {
        "status": "parsed",
        "reason": None,
        "rows": [],
    }
    assert result.parse_status == "parsed"


@pytest.mark.parametrize("summary", ["合计：0.00", "Total: 0.00"])
def test_amount_total_zero_is_truncated_not_explicit_zero(summary: str) -> None:
    """金额合计 0.00 不是行数声明：无数据行时应判为 text_truncated。"""
    text = f"""成交明细 Trade Detail
| 日期 | 合约 | 方向 | 数量 | 价格 |
{summary}
"""
    result = parse_ctp_sections(text)
    assert result.sections["trades"] == {
        "status": "unparsed",
        "reason": "text_truncated",
        "rows": None,
    }
    assert result.parse_status == "partial"


@pytest.mark.parametrize("summary", ["Total: 0 rows", "合计：0 笔"])
def test_total_zero_rows_is_explicit_zero(summary: str) -> None:
    """带行数单位的 0 合计是明确 0 条，应输出 parsed/rows=[]。"""
    text = f"""成交明细 Trade Detail
| 日期 | 合约 | 方向 | 数量 | 价格 |
{summary}
"""
    result = parse_ctp_sections(text)
    assert result.sections["trades"] == {
        "status": "parsed",
        "reason": None,
        "rows": [],
    }
    assert result.parse_status == "parsed"


def test_nonzero_total_without_rows_is_truncated_not_explicit_zero() -> None:
    """截断文本“共 10 条”不得被子串 ``0 条`` 误判为明确 0 条。"""
    text = """成交明细 Trade Detail
| 日期 | 合约 | 方向 | 数量 | 价格 |
共 10 条
"""
    result = parse_ctp_sections(text)
    assert result.sections["trades"] == {
        "status": "unparsed",
        "reason": "text_truncated",
        "rows": None,
    }
    assert result.parse_status == "partial"


def test_invalid_numeric_and_date_rows_dropped_with_warnings() -> None:
    text = """成交明细 Trade Detail
| 日期 | 合约 | 方向 | 数量 | 价格 |
|2026-10-21|rb2701|买|abc|3044|
|2026/13/40|rb2701|买|1|3044|
|2026-10-22|rb2701|买|1|3050|
"""
    result = parse_ctp_sections(text)
    rows = result.sections["trades"]["rows"]
    assert len(rows) == 1
    assert rows[0]["quantity"] == "1"
    assert rows[0]["price"] == "3050"
    assert all(row.get("quantity") != "0" for row in rows)

    invalid = [item for item in result.warnings if item["reason"] == "row_invalid"]
    assert len(invalid) == 2
    assert {item["line"] for item in invalid} == {3, 4}
    assert all("quantity" in item["fields"] or "date" in item["fields"] for item in invalid)


def test_raw_limits_fail_closed() -> None:
    with pytest.raises(SettlementTooLargeError, match="上限"):
        parse_ctp_sections("x\n" * (MAX_RAW_LINES + 1))
    with pytest.raises(SettlementTooLargeError, match="上限"):
        parse_ctp_sections("x" * (MAX_RAW_BYTES + 1))


async def _seed_account(db, account_id: int) -> None:
    async with db.session() as session:
        if await session.get(models.TradeAccount, account_id) is None:
            session.add(
                models.TradeAccount(
                    id=account_id,
                    name=f"doc-acct-{account_id}",
                    broker_id="9999",
                    user_id=f"u-doc-{account_id}",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front=f"tcp://td-{account_id}",
                )
            )


async def _document_counts(db, account_id: int) -> tuple[int, int]:
    async with db.session() as session:
        settlements = (
            await session.execute(
                select(func.count()).select_from(models.Settlement).where(
                    models.Settlement.account_id == account_id
                )
            )
        ).scalar_one()
        documents = (
            await session.execute(
                select(func.count())
                .select_from(models.SettlementDocument)
                .join(
                    models.Settlement,
                    models.Settlement.id == models.SettlementDocument.settlement_id,
                )
                .where(models.Settlement.account_id == account_id)
            )
        ).scalar_one()
    return int(settlements), int(documents)


async def test_document_failure_rolls_back_settlement_row(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_account(db, 501)
    monkeypatch.setattr(settlement_module, "database", db)

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("document write failed")

    monkeypatch.setattr(settlement_module, "_upsert_document", _boom)
    document = SettlementDocumentInput(
        raw_format="ctp_text",
        raw_text=SAMPLE_CTP,
        sections=parse_ctp_sections(SAMPLE_CTP).sections,
        parse_status="parsed",
    )
    with pytest.raises(RuntimeError, match="document write failed"):
        await settlement_module.import_settlement(
            date=datetime(2026, 10, 21, 16, 0, tzinfo=UTC),
            source="ctp:501",
            account_id=501,
            positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
            document=document,
        )
    assert await _document_counts(db, 501) == (0, 0)


async def test_reimport_is_idempotent_and_reuses_sections_by_sha(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_account(db, 502)
    monkeypatch.setattr(settlement_module, "database", db)
    day = datetime(2026, 10, 21, 16, 0, tzinfo=UTC)
    parsed = parse_ctp_sections(SAMPLE_CTP)
    document = SettlementDocumentInput(
        raw_format="ctp_text",
        raw_text=SAMPLE_CTP,
        sections=parsed.sections,
        parse_status=parsed.parse_status,
        parse_warnings=parsed.warnings,
    )
    await settlement_module.import_settlement(
        date=day,
        source="ctp:502",
        account_id=502,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
        equity=Decimal("1000000.00"),
        document=document,
    )
    async with db.session() as session:
        first = (
            await session.execute(select(models.SettlementDocument))
        ).scalars().one()
        first_sha = first.raw_sha256
        assert first.raw_text == SAMPLE_CTP
        assert first.raw_bytes == len(SAMPLE_CTP.encode("utf-8"))
        assert first.raw_format == "ctp_text"
        assert first.parse_status == "parsed"
        assert first.sections["trades"]["status"] == "parsed"

    # 同 raw_sha256 重导：把 sections 篡改成空骨架，存储仍复用首次解析结果。
    tampered = parse_ctp_sections(SAMPLE_CTP).sections
    tampered["trades"] = {"status": "absent", "reason": None, "rows": None}
    await settlement_module.import_settlement(
        date=day,
        source="ctp:502",
        account_id=502,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
        equity=Decimal("1000000.00"),
        document=SettlementDocumentInput(
            raw_format="ctp_text",
            raw_text=SAMPLE_CTP,
            sections=tampered,
            parse_status="parsed",
        ),
    )
    assert await _document_counts(db, 502) == (1, 1)
    async with db.session() as session:
        stored = (
            await session.execute(select(models.SettlementDocument))
        ).scalars().one()
        assert stored.raw_sha256 == first_sha
        assert stored.sections["trades"]["status"] == "parsed"


async def test_snapshot_and_json_minimal_sections(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_account(db, 503)
    monkeypatch.setattr(settlement_module, "database", db)
    day = datetime(2026, 10, 21, 16, 0, tzinfo=UTC)
    positions = [SettlementPosition("rb2701", "LONG", Decimal("2"), Decimal("3044"))]

    snapshot_document = build_document(
        positions=positions,
        equity=Decimal("100000"),
        parse_status="snapshot_only",
    )
    await settlement_module.import_settlement(
        date=day,
        source="ctp:503",
        account_id=503,
        positions=positions,
        equity=Decimal("100000"),
        document=snapshot_document,
    )
    json_document = build_document(
        positions=positions,
        equity=Decimal("100000"),
        cash={"available": Decimal("90000")},
        parse_status="raw_missing",
    )
    await settlement_module.import_settlement(
        date=day,
        source="broker-json",
        account_id=503,
        positions=positions,
        equity=Decimal("100000"),
        cash={"available": Decimal("90000")},
        document=json_document,
    )

    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.SettlementDocument).order_by(models.SettlementDocument.id)
            )
        ).scalars().all()
    snapshot, normalized = rows
    assert snapshot.raw_text is None
    assert snapshot.raw_format is None
    assert snapshot.parse_status == "snapshot_only"
    assert snapshot.sections["funds"]["status"] == "parsed"
    assert snapshot.sections["positions"]["status"] == "parsed"
    assert snapshot.sections["trades"]["status"] == "absent"

    assert normalized.raw_text is None
    assert normalized.parse_status == "raw_missing"
    assert normalized.sections["funds"]["status"] == "parsed"
    assert normalized.sections["positions"]["rows"][0]["avg_price"] == "3044"
    assert normalized.sections["cash_flows"]["status"] == "absent"


async def test_too_large_document_does_not_write_either_table(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_account(db, 504)
    monkeypatch.setattr(settlement_module, "database", db)
    huge = "x\n" * (MAX_RAW_LINES + 1)
    document = SettlementDocumentInput(
        raw_format="ctp_text",
        raw_text=huge,
        sections=parse_ctp_sections(SAMPLE_CTP).sections,
        parse_status="parsed",
    )
    with pytest.raises(SettlementTooLargeError):
        await settlement_module.import_settlement(
            date=datetime(2026, 10, 21, 16, 0, tzinfo=UTC),
            source="ctp:504",
            account_id=504,
            positions=[],
            document=document,
        )
    assert await _document_counts(db, 504) == (0, 0)
