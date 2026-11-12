"""结算导入对账测试（M4-E-C）。"""

from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.trading.application import settlement as settlement_module
from futures_trading.trading.application.settlement import (
    SettlementPosition,
    _cst_day_start,
    diff_positions,
    parse_ctp_settlement,
    parse_settlement_csv,
    should_snapshot,
)
from futures_trading.trading.infrastructure.persistence import models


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


def test_parse_csv_direction_aliases() -> None:
    """F-56：中文“多/空”与英文别名必须正确映射，不得都落到 SHORT。"""
    groups = parse_settlement_csv(
        "合约,方向,持仓量\nrb2701,多,2\nrb2701,空,1\nhc2701,LONG,1\nhc2701,SELL,1\n"
    )
    directions = {
        (item.contract, item.direction): item.quantity
        for item in groups[0]["positions"]
    }
    assert directions == {
        ("rb2701", "LONG"): Decimal("2"),
        ("rb2701", "SHORT"): Decimal("1"),
        ("hc2701", "LONG"): Decimal("1"),
        ("hc2701", "SHORT"): Decimal("1"),
    }


def test_parse_csv_carries_equity_per_group() -> None:
    """F-31：CSV 的权益列必须随分组返回，供 import 写入 diff_summary。"""
    groups = parse_settlement_csv(
        "合约,方向,持仓量,权益,日期,来源\n"
        "rb2701,LONG,2,1000000.00,2026-11-03,broker\n"
        "rb2701,多,1,1000000.00,2026-11-03,broker\n"
        "hc2701,LONG,1,,2026-11-03,other\n"
    )
    by_source = {group["source"]: group for group in groups}
    assert by_source["broker"]["equity"] == Decimal("1000000.00")
    # 无权益列的行组不产生 0，保持 None（未知）
    assert by_source["other"]["equity"] is None


def test_csv_without_date_uses_cst_natural_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-32：北京时间 00:00–07:59 无日期导入不得落到前一日。"""
    cst = ZoneInfo("Asia/Shanghai")
    # 北京 11-04 07:30 = UTC 11-03 23:30，旧实现取 UTC 日期会落 11-03。
    assert _cst_day_start(datetime(2026, 11, 4, 7, 30, tzinfo=cst)).date().isoformat() == (
        "2026-11-04"
    )
    monkeypatch.setattr(
        settlement_module,
        "_cst_day_start",
        lambda: datetime(2026, 11, 4, tzinfo=cst),
    )
    groups = parse_settlement_csv("合约,方向,持仓量\nrb2701,多,1\n")
    day = groups[0]["date"]
    assert day.astimezone(cst).date().isoformat() == "2026-11-04"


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


async def _seed_trade(db, *, account_id: int, instance_id: str, quantity: str) -> None:
    async with db.session() as session:
        if await session.get(models.TradeAccount, account_id) is None:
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
        order = models.Order(
            order_id=f"o-{account_id}",
            idempotency_key=f"k-{account_id}",
            account_id=account_id,
            instance_id=instance_id,
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal(quantity),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                account_id=account_id,
                quantity=Decimal(quantity),
                price=Decimal("3000"),
                trade_id=f"T-{account_id}",
                ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
            )
        )


@pytest.mark.asyncio
async def test_import_settlement_diff_only_selected_account(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-02：A 的结算 diff 只含 A 持仓，B 数据不参与。"""
    await _seed_trade(db, account_id=101, instance_id="si-a", quantity="2")
    await _seed_trade(db, account_id=102, instance_id="si-b", quantity="5")
    monkeypatch.setattr(settlement_module, "database", db)
    day = datetime(2026, 11, 2, 16, 0, tzinfo=UTC)
    result_a = await settlement_module.import_settlement(
        date=day,
        source="ctp:101",
        account_id=101,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
        equity=Decimal("100000"),
    )
    assert result_a["ok"] is True
    assert result_a["local_position_count"] == 1
    assert result_a["position_diffs"] == []
    result_b = await settlement_module.import_settlement(
        date=day,
        source="ctp:102",
        account_id=102,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("5"))],
    )
    assert result_b["ok"] is True
    assert result_b["local_position_count"] == 1
    async with db.session() as session:
        rows = (
            await session.execute(select(models.Settlement).order_by(models.Settlement.id))
        ).scalars().all()
    assert [(row.account_id, row.source) for row in rows] == [
        (101, "ctp:101"),
        (102, "ctp:102"),
    ]
    # 幂等：同账号同日同来源覆盖，不新增行
    await settlement_module.import_settlement(
        date=day,
        source="ctp:101",
        account_id=101,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
    )
    async with db.session() as session:
        assert (
            await session.execute(select(models.Settlement))
        ).scalars().all().__len__() == 2


async def test_import_without_account_is_legacy_and_never_diffs(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-4：无账号导入不做跨账号 diff，显式标记 legacy_all_accounts。"""
    await _seed_trade(db, account_id=101, instance_id="si-a", quantity="2")
    await _seed_trade(db, account_id=102, instance_id="si-b", quantity="5")
    monkeypatch.setattr(settlement_module, "database", db)
    day = datetime(2026, 11, 2, 16, 0, tzinfo=UTC)
    result = await settlement_module.import_settlement(
        date=day,
        source="manual-legacy",
        account_id=None,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("999"))],
    )
    assert result["legacy_all_accounts"] is True
    assert result["ok"] is False
    assert result["position_diffs"] == []  # 不做跨账号 diff
    assert result["local_position_count"] is None
    assert result["account_id"] is None
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.source == "manual-legacy")
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].account_id is None
    assert rows[0].diff_summary["legacy_all_accounts"] is True

    # 同 (NULL, date, source) 覆盖，不新增行
    await settlement_module.import_settlement(
        date=day,
        source="manual-legacy",
        account_id=None,
        positions=[],
    )
    async with db.session() as session:
        count = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.source == "manual-legacy")
            )
        ).scalars().all()
    assert len(count) == 1
