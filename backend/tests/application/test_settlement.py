"""结算导入对账测试（M4-E-C）。"""

from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.trading.application.settlement import (
    SettlementPosition,
    diff_positions,
    parse_ctp_settlement,
    parse_settlement_csv,
    should_snapshot,
)
from futures_trading.trading.application.settlement import import_service as settlement_module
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
    assert should_snapshot(datetime(2026, 11, 3, 7, 30, tzinfo=UTC))  # 15:30 CST
    assert not should_snapshot(datetime(2026, 11, 3, 7, 29, tzinfo=UTC))


def test_snapshot_window_starts_at_1530_cst() -> None:
    """日终自动持仓快照窗口从 15:30 起（覆盖国债 15:15 收盘后回报）。"""
    cst = ZoneInfo("Asia/Shanghai")
    assert not should_snapshot(datetime(2026, 11, 3, 15, 0, tzinfo=cst))
    assert not should_snapshot(datetime(2026, 11, 3, 15, 29, tzinfo=cst))
    assert should_snapshot(datetime(2026, 11, 3, 15, 30, tzinfo=cst))
    assert should_snapshot(datetime(2026, 11, 3, 16, 0, tzinfo=cst))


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
    assert settlement_module._cst_day_start(datetime(2026, 11, 4, 7, 30, tzinfo=cst)).date().isoformat() == (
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


async def _seed_extra_trade(
    db,
    *,
    account_id: int,
    instance_id: str,
    direction: str,
    offset: str,
    quantity: str,
    tag: str,
    ts: datetime,
) -> None:
    """追加一笔指定实例/方向的成交（订单号按 tag 唯一）。"""
    async with db.session() as session:
        order = models.Order(
            order_id=f"o-{tag}",
            idempotency_key=f"k-{tag}",
            account_id=account_id,
            instance_id=instance_id,
            contract="rb2701",
            symbol="rb",
            direction=direction,
            offset=offset,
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
                trade_id=f"T-{tag}",
                ts=ts,
            )
        )


@pytest.mark.asyncio
async def test_import_settlement_diff_uses_account_level_projection(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3 实例各开 1 + manual 平 3：账号级 diff 应为空（实例级会报 4 条差异）。"""
    await _seed_trade(db, account_id=201, instance_id="strategy-a", quantity="1")
    for tag, instance_id in (("b", "strategy-b"), ("c", "strategy-c")):
        await _seed_extra_trade(
            db,
            account_id=201,
            instance_id=instance_id,
            direction="LONG",
            offset="OPEN",
            quantity="1",
            tag=f"201-{tag}",
            ts=datetime(2026, 11, 2, 10, 1, tzinfo=UTC),
        )
    await _seed_extra_trade(
        db,
        account_id=201,
        instance_id="manual",
        direction="SHORT",
        offset="CLOSE",
        quantity="3",
        tag="201-close",
        ts=datetime(2026, 11, 2, 10, 3, tzinfo=UTC),
    )
    monkeypatch.setattr(settlement_module, "database", db)
    result = await settlement_module.import_settlement(
        date=datetime(2026, 11, 2, 16, 0, tzinfo=UTC),
        source="ctp:201",
        account_id=201,
        positions=[],
    )
    assert result["ok"] is True
    assert result["local_position_count"] == 0
    assert result["position_diffs"] == []


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_import_persists_original_positions(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """结算单原始持仓必须留档（含缺失均价 None），供以后重算。"""
    await _seed_trade(db, account_id=301, instance_id="si-pos", quantity="2")
    monkeypatch.setattr(settlement_module, "database", db)
    day = datetime(2026, 11, 4, 16, 0, tzinfo=UTC)
    await settlement_module.import_settlement(
        date=day,
        source="ctp:301",
        account_id=301,
        positions=[
            SettlementPosition("rb2701", "LONG", Decimal("2"), Decimal("3044.5")),
            SettlementPosition("hc2701", "SHORT", Decimal("1")),
        ],
        equity=Decimal("100000"),
    )
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.source == "ctp:301")
            )
        ).scalar_one()
    assert row.settlement_positions == [
        {
            "contract": "rb2701",
            "direction": "LONG",
            "quantity": "2",
            "avg_price": "3044.5",
        },
        {
            "contract": "hc2701",
            "direction": "SHORT",
            "quantity": "1",
            "avg_price": None,
        },
    ]

    # 明确来源无持仓时写 []（区别于旧行 NULL=source_missing），且覆盖不新增行。
    await settlement_module.import_settlement(
        date=day, source="ctp:301", account_id=301, positions=[]
    )
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.source == "ctp:301")
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].settlement_positions == []


@pytest.mark.asyncio
async def test_legacy_settlement_row_keeps_null_source_missing(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧行不回填：settlement_positions IS NULL 即 source_missing。"""
    monkeypatch.setattr(settlement_module, "database", db)
    async with db.session() as session:
        session.add(
            models.Settlement(
                account_id=None,
                date=datetime(2026, 11, 5, 16, 0, tzinfo=UTC),
                source="legacy-null",
                diff_summary={"ok": False, "reason": "account_id_missing_no_cross_account_diff"},
            )
        )
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.Settlement).where(
                    models.Settlement.source == "legacy-null"
                )
            )
        ).scalar_one()
    assert row.settlement_positions is None


@pytest.mark.asyncio
async def test_import_overwrites_positions_idempotently(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同 (account,date,source) 重复导入覆盖原始持仓，不新增行。"""
    await _seed_trade(db, account_id=302, instance_id="si-overwrite", quantity="2")
    monkeypatch.setattr(settlement_module, "database", db)
    day = datetime(2026, 11, 6, 16, 0, tzinfo=UTC)
    await settlement_module.import_settlement(
        date=day,
        source="ctp:302",
        account_id=302,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"), Decimal("3044"))],
    )
    await settlement_module.import_settlement(
        date=day,
        source="ctp:302",
        account_id=302,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("1"), Decimal("3050"))],
    )
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.source == "ctp:302")
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].settlement_positions == [
        {
            "contract": "rb2701",
            "direction": "LONG",
            "quantity": "1",
            "avg_price": "3050",
        }
    ]


async def test_local_positions_uses_coalesce_owner_for_mismatched_trade(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2：Trade.account_id 与 Order.account_id 不一致时按 coalesce 归属。

    订单 101 + 成交 102：成交归 102（Trade 优先），101 的结算不得看到该持仓；
    若按 ``Order.account_id`` 过滤，净额会被错误算到 101。
    """
    async with db.session() as session:
        for account_id in (101, 102):
            if await session.get(models.TradeAccount, account_id) is None:
                session.add(
                    models.TradeAccount(
                        id=account_id,
                        name=f"coalesce-acct-{account_id}",
                        broker_id="9999",
                        user_id=f"u-coalesce-{account_id}",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front=f"tcp://td-{account_id}",
                    )
                )
        await session.flush()
        order = models.Order(
            order_id="o-coalesce",
            idempotency_key="k-coalesce",
            account_id=101,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("2"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal("2"),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                account_id=102,
                quantity=Decimal("2"),
                price=Decimal("3000"),
                trade_id="T-coalesce",
                ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
            )
        )

    monkeypatch.setattr(settlement_module, "database", db)
    day = datetime(2026, 11, 2, 16, 0, tzinfo=UTC)
    order_owner = await settlement_module.import_settlement(
        date=day, source="ctp:101", account_id=101, positions=[]
    )
    assert order_owner["local_position_count"] == 0
    assert order_owner["position_diffs"] == []

    trade_owner = await settlement_module.import_settlement(
        date=day,
        source="ctp:102",
        account_id=102,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
    )
    assert trade_owner["local_position_count"] == 1
    assert trade_owner["position_diffs"] == []
    assert trade_owner["ok"] is True


def test_parse_ctp_exposes_seven_sections_for_document() -> None:
    """Wave S2-A：CTP 解析结果附带固定 7 板块，供 import 写 document。"""
    text = """日期 Date：20261021
资金状况 Account Summary
客户权益 Client Equity：             1000000.00
可用资金 Fund Avail.：               900000.00
持仓明细 Position Detail
| 合约 | 买/卖 | 手数 | 开仓价 |
| Instrument | B/S | Lots | Open Price |
|rb2701|买|2|3044|
"""
    result = parse_ctp_settlement(text)
    sections = result["sections"]
    assert sections["version"] == 1
    assert result["parse_status"] == "parsed"
    assert sections["funds"]["status"] == "parsed"
    assert sections["positions"]["status"] == "parsed"
    assert sections["trades"]["status"] == "absent"
    assert result["positions"][0].contract == "rb2701"
    assert result["positions"][0].direction == "LONG"


@pytest.mark.asyncio
async def test_new_import_without_document_does_not_fabricate_raw(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧调用/测试不传 document 时不伪造原文；后续详情推导 legacy_missing。"""
    monkeypatch.setattr(settlement_module, "database", db)
    await settlement_module.import_settlement(
        date=datetime(2026, 11, 7, 16, 0, tzinfo=UTC),
        source="manual-no-doc",
        account_id=None,
        positions=[],
    )
    async with db.session() as session:
        settlement = (
            await session.execute(
                select(models.Settlement).where(
                    models.Settlement.source == "manual-no-doc"
                )
            )
        ).scalar_one()
        documents = (
            await session.execute(
                select(models.SettlementDocument).where(
                    models.SettlementDocument.settlement_id == settlement.id
                )
            )
        ).scalars().all()
    assert documents == []


def test_normalize_business_day_uses_cst_natural_day() -> None:
    """表单/JSON/CSV/快照入口统一到 CST 自然日 00:00 → UTC（INV-S2-17）。"""
    cst = ZoneInfo("Asia/Shanghai")
    expected = datetime(2026, 11, 2, 16, 0, tzinfo=UTC)
    # naive（表单 YYYY-MM-DD）按 CST 解释。
    assert settlement_module.normalize_business_day(datetime(2026, 11, 3)) == expected
    # aware 输入取 CST 自然日，丢弃时刻。
    assert (
        settlement_module.normalize_business_day(datetime(2026, 11, 3, 15, 30, tzinfo=cst))
        == expected
    )
    # 历史 UTC 00:00 行 = CST 08:00，同属 11-03。
    assert (
        settlement_module.normalize_business_day(datetime(2026, 11, 3, 0, 0, tzinfo=UTC))
        == expected
    )
    # UTC→CST 自然日边界：15:59:59 仍是 11-03，16:00:00 已跨到 11-04。
    assert (
        settlement_module.normalize_business_day(datetime(2026, 11, 3, 15, 59, 59, tzinfo=UTC))
        == expected
    )
    assert settlement_module.normalize_business_day(
        datetime(2026, 11, 3, 16, 0, tzinfo=UTC)
    ) == datetime(2026, 11, 3, 16, 0, tzinfo=UTC)


def test_cst_day_start_crosses_utc_midnight_at_cst_boundary() -> None:
    """无日期 CSV 的当天零点按 CST 自然日取，UTC 16:00 才换日。"""
    assert settlement_module._cst_day_start(datetime(2026, 11, 3, 15, 59, 59, tzinfo=UTC)).date() == date(
        2026, 11, 3
    )
    assert settlement_module._cst_day_start(datetime(2026, 11, 3, 16, 0, tzinfo=UTC)).date() == date(
        2026, 11, 4
    )


@pytest.mark.asyncio
async def test_form_naive_and_csv_same_cst_day_upsert_single_row(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """表单 naive 日期与 CSV 文本日期导入同一 CST 日，只落一行（INV-S2-07）。"""
    await _seed_trade(db, account_id=401, instance_id="si-day", quantity="2")
    monkeypatch.setattr(settlement_module, "database", db)
    expected = datetime(2026, 11, 2, 16, 0, tzinfo=UTC)

    first = await settlement_module.import_settlement(
        date=datetime(2026, 11, 3),
        source="broker",
        account_id=401,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
    )
    assert first["date"] == expected.isoformat()

    groups = parse_settlement_csv(
        "合约,方向,持仓量,日期\nrb2701,LONG,2,2026-11-03\n",
        default_source="broker",
    )
    assert groups[0]["date"] == expected
    for group in groups:
        await settlement_module.import_settlement(
            date=group["date"],
            source=group["source"],
            account_id=401,
            positions=group["positions"],
        )

    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.source == "broker")
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].date == expected


@pytest.mark.asyncio
async def test_import_reuses_legacy_utc_midnight_row_of_same_cst_day(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """历史 UTC 00:00 行与新旧口径同属 CST 自然日时沿用旧 date，不重复插入。"""
    await _seed_trade(db, account_id=402, instance_id="si-legacy-day", quantity="2")
    monkeypatch.setattr(settlement_module, "database", db)
    legacy_day = datetime(2026, 11, 3, 0, 0, tzinfo=UTC)
    async with db.session() as session:
        session.add(
            models.Settlement(
                account_id=402,
                date=legacy_day,
                source="broker",
                diff_summary={"ok": True},
                settlement_positions=[],
            )
        )

    result = await settlement_module.import_settlement(
        date=datetime(2026, 11, 3),  # 表单 naive = CST 11-03 00:00
        source="broker",
        account_id=402,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
    )

    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.source == "broker")
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].date == legacy_day
    assert result["date"] == legacy_day.isoformat()
    assert rows[0].settlement_positions == [
        {
            "contract": "rb2701",
            "direction": "LONG",
            "quantity": "2",
            "avg_price": None,
        }
    ]
