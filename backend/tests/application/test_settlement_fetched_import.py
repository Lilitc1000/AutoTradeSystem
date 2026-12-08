"""Wave S3-A：柜台拉取结果解析/导入薄封装（W3-05/06/07 相关）。

- 解码/上限/空/解析/日期归属全部有限分类，失败两表零写入；
- 无日期 → DAY_UNKNOWN；内容日期早于 job 目标日 → NO_NEW_SETTLEMENT，
  晚于目标日 → DATE_MISMATCH；
- 成功只走 ``import_settlement``（source='ctp'、raw_format='ctp_text'），
  结算行与 document 同事务；已有正式单 → already_present 零写入；
- 解析函数本身不落库。
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.trading.application.settlement import (
    FetchedSettlementError,
    import_fetched_settlement,
    parse_fetched_settlement,
)
from futures_trading.trading.application.settlement import import_service as settlement_module
from futures_trading.trading.infrastructure.persistence import models

CTP_TEXT = """日期 Date：20261103
资金状况 Account Summary
客户权益 Client Equity：             1000000.00
可用资金 Fund Avail.：               900000.00
保证金占用 Margin Occupied：          100000.00
持仓明细 Position Detail
| 合约 | 买/卖 | 手数 | 开仓价 |
| Instrument | B/S | Lots | Open Price |
|rb2701|买|2|3044|
SECRET_RAW_TOKEN
"""


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("gbk")).decode("ascii")


async def _seed_account(db, account_id: int) -> None:
    async with db.session() as session:
        session.add(
            models.TradeAccount(
                id=account_id,
                name=f"acct-{account_id}",
                broker_id="9999",
                user_id=f"u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
            )
        )
        await session.flush()


@pytest.mark.asyncio
async def test_parse_fetched_settlement_does_not_write_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未给 account_id 时只解析、不访问 DB。"""

    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("解析不得访问数据库")

    monkeypatch.setattr(
        settlement_module.database,
        "session",
        _forbidden,
    )
    parsed = await parse_fetched_settlement(_b64(CTP_TEXT), "2026-11-03", packets=3)
    assert parsed["date"] == datetime(2026, 11, 2, 16, 0, tzinfo=UTC)
    assert parsed["equity"] == Decimal("1000000.00")
    assert parsed["positions"][0].contract == "rb2701"
    assert parsed["sections"]["version"] == 1
    assert parsed["parse_status"] in {"parsed", "partial"}
    assert parsed["raw_text"] == CTP_TEXT
    assert parsed["packets"] == 3
    assert parsed["imported"] is False


@pytest.mark.asyncio
async def test_parse_fetched_settlement_invalid_base64_is_decode_failed() -> None:
    with pytest.raises(FetchedSettlementError, match="DECODE_FAILED"):
        await parse_fetched_settlement("%%%not-base64%%%", "2026-11-03")


@pytest.mark.asyncio
async def test_parse_fetched_settlement_empty_is_empty() -> None:
    with pytest.raises(FetchedSettlementError) as exc:
        await parse_fetched_settlement(
            base64.b64encode(b" \r\n\t").decode("ascii"), "2026-11-03"
        )
    assert exc.value.code == "EMPTY"


@pytest.mark.asyncio
async def test_parse_fetched_settlement_bad_gbk_is_decode_failed() -> None:
    with pytest.raises(FetchedSettlementError) as exc:
        await parse_fetched_settlement(
            base64.b64encode(b"\xff\xfe").decode("ascii"), "2026-11-03"
        )
    assert exc.value.code == "DECODE_FAILED"


@pytest.mark.asyncio
async def test_parse_fetched_settlement_byte_limit_is_too_large() -> None:
    raw = b"a" * (2 * 1024 * 1024 + 1)
    with pytest.raises(FetchedSettlementError) as exc:
        await parse_fetched_settlement(
            base64.b64encode(raw).decode("ascii"), "2026-11-03"
        )
    assert exc.value.code == "TOO_LARGE"


@pytest.mark.asyncio
async def test_parse_fetched_settlement_line_limit_is_too_large() -> None:
    raw = b"a\n" * 20001
    with pytest.raises(FetchedSettlementError) as exc:
        await parse_fetched_settlement(
            base64.b64encode(raw).decode("ascii"), "2026-11-03"
        )
    assert exc.value.code == "TOO_LARGE"


@pytest.mark.asyncio
async def test_parse_fetched_settlement_without_date_is_day_unknown() -> None:
    text = "资金状况 Account Summary\n客户权益 Client Equity： 1000000.00\n"
    with pytest.raises(FetchedSettlementError) as exc:
        await parse_fetched_settlement(_b64(text), "2026-11-03")
    assert exc.value.code == "DAY_UNKNOWN"


@pytest.mark.asyncio
async def test_parse_fetched_settlement_previous_day_is_no_new_settlement() -> None:
    """无交易时柜台返回上一交易日单：不是日期异常，而是“尚无新结算单”。"""
    text = CTP_TEXT.replace("20261103", "20261102")
    with pytest.raises(FetchedSettlementError, match="NO_NEW_SETTLEMENT"):
        await parse_fetched_settlement(_b64(text), "2026-11-03")


@pytest.mark.asyncio
async def test_parse_fetched_settlement_future_day_is_date_mismatch() -> None:
    """未来日期仍属异常（DATE_MISMATCH），不得按空类吞掉。"""
    text = CTP_TEXT.replace("20261103", "20261104")
    with pytest.raises(FetchedSettlementError, match="DATE_MISMATCH"):
        await parse_fetched_settlement(_b64(text), "2026-11-03")


@pytest.mark.asyncio
async def test_parse_fetched_settlement_no_funds_no_positions_is_parse_failed() -> None:
    """W3-05：无资金且无持仓 → PARSE_FAILED。"""
    text = "日期 Date：20261103\n备注：本日无交易\n"
    with pytest.raises(FetchedSettlementError) as exc:
        await parse_fetched_settlement(_b64(text), "2026-11-03")
    assert exc.value.code == "PARSE_FAILED"


@pytest.mark.asyncio
async def test_import_fetched_settlement_writes_both_tables(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3-06：source='ctp'、raw_format='ctp_text'、结算行/document 同事务。"""
    await _seed_account(db, 9001)
    monkeypatch.setattr(settlement_module, "database", db)

    result = await import_fetched_settlement(
        account_id=9001,
        raw_b64=_b64(CTP_TEXT),
        trading_day="2026-11-03",
        packets=3,
    )
    assert result["imported"] is True
    assert result["already_present"] is False
    assert result["source"] == "ctp"

    async with db.session() as session:
        settlement = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.account_id == 9001)
            )
        ).scalar_one()
        document = (
            await session.execute(
                select(models.SettlementDocument).where(
                    models.SettlementDocument.settlement_id == settlement.id
                )
            )
        ).scalar_one()
    assert settlement.source == "ctp"
    assert settlement.date == datetime(2026, 11, 2, 16, 0, tzinfo=UTC)
    assert settlement.settlement_positions[0]["contract"] == "rb2701"
    assert document.raw_format == "ctp_text"
    assert document.raw_text == CTP_TEXT
    assert document.parse_status in {"parsed", "partial"}
    assert document.sections["version"] == 1


@pytest.mark.asyncio
async def test_import_fetched_settlement_document_failure_rolls_back(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3-06：document 写失败 → 结算行一并回滚，两表零新行。"""
    await _seed_account(db, 9002)
    monkeypatch.setattr(settlement_module, "database", db)

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("document write failed")

    monkeypatch.setattr(settlement_module, "_upsert_document", _boom)
    with pytest.raises(RuntimeError, match="document write failed"):
        await import_fetched_settlement(
            account_id=9002,
            raw_b64=_b64(CTP_TEXT),
            trading_day="2026-11-03",
        )

    async with db.session() as session:
        assert (
            await session.execute(select(models.Settlement))
        ).scalars().all() == []
        assert (
            await session.execute(select(models.SettlementDocument))
        ).scalars().all() == []


@pytest.mark.asyncio
async def test_import_fetched_settlement_already_present_skips_parse_and_write(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3-07 相关：已有正式单 → already_present，不解析（坏 b64 也不报错）不写。"""
    await _seed_account(db, 9003)
    monkeypatch.setattr(settlement_module, "database", db)
    async with db.session() as session:
        session.add(
            models.Settlement(
                account_id=9003,
                date=datetime(2026, 11, 2, 16, 0, tzinfo=UTC),
                source="simnow",
                diff_summary={"ok": True},
                settlement_positions=[],
            )
        )

    result = await import_fetched_settlement(
        account_id=9003,
        raw_b64="not-base64",
        trading_day="2026-11-03",
    )
    assert result["already_present"] is True
    assert result["imported"] is False

    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.account_id == 9003)
            )
        ).scalars().all()
        documents = (
            await session.execute(select(models.SettlementDocument))
        ).scalars().all()
    assert len(rows) == 1 and rows[0].source == "simnow"
    assert documents == []


@pytest.mark.asyncio
async def test_import_fetched_settlement_second_run_is_already_present(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重复拉取幂等：第二次 already_present，两表仍各一行。"""
    await _seed_account(db, 9004)
    monkeypatch.setattr(settlement_module, "database", db)
    first = await import_fetched_settlement(
        account_id=9004,
        raw_b64=_b64(CTP_TEXT),
        trading_day="2026-11-03",
    )
    second = await import_fetched_settlement(
        account_id=9004,
        raw_b64=_b64(CTP_TEXT),
        trading_day="2026-11-03",
    )
    assert first["imported"] is True
    assert second["already_present"] is True
    async with db.session() as session:
        settlements = (
            await session.execute(select(models.Settlement))
        ).scalars().all()
        documents = (
            await session.execute(select(models.SettlementDocument))
        ).scalars().all()
    assert len(settlements) == 1
    assert len(documents) == 1


CTP_TEXT_NO_DATE = """资金状况 Account Summary
客户权益 Client Equity：             1000000.00
可用资金 Fund Avail.：               900000.00
持仓明细 Position Detail
| 合约 | 买/卖 | 手数 | 开仓价 |
| Instrument | B/S | Lots | Open Price |
|rb2701|买|2|3044|
"""


@pytest.mark.asyncio
async def test_without_date_uses_broker_trading_day_fallback() -> None:
    """INV-S3-08：内容无日期 → 柜台 TradingDay 回退，再与 job day 等值。"""
    parsed = await parse_fetched_settlement(
        _b64(CTP_TEXT_NO_DATE),
        "2026-11-03",
        broker_trading_day="20261103",
    )
    assert parsed["date"] == datetime(2026, 11, 2, 16, 0, tzinfo=UTC)
    assert parsed["equity"] == Decimal("1000000.00")


@pytest.mark.asyncio
async def test_without_date_and_broker_day_earlier_is_no_new_settlement() -> None:
    """回退的柜台 TradingDay 早于目标日 → 同样视为尚无新结算单。"""
    with pytest.raises(FetchedSettlementError, match="NO_NEW_SETTLEMENT"):
        await parse_fetched_settlement(
            _b64(CTP_TEXT_NO_DATE),
            "2026-11-03",
            broker_trading_day="20261102",
        )


@pytest.mark.asyncio
async def test_without_date_and_without_broker_day_is_day_unknown() -> None:
    with pytest.raises(FetchedSettlementError) as exc:
        await parse_fetched_settlement(_b64(CTP_TEXT_NO_DATE), "2026-11-03")
    assert exc.value.code == "DAY_UNKNOWN"
