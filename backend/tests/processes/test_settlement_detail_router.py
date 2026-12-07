"""Wave S2-B：结算单详情/CSV 导出路由（鉴权、快照、旧行、审计、异常）。

覆盖 WS2-08～16 的路由侧：owner/admin/NULL 权限矩阵、快照 superseded 404、
详情白名单与原文/PII 不泄露、旧行 ``legacy_missing`` 派生持仓、CSV 响应头/
BOM、空导出 422、构建异常不返回半截、审计不含内容。

路由即 async 函数，直接调用验证；真实 PG 由 ``db`` fixture 提供。
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi import HTTPException
from fastapi import Response as FastAPIResponse
from sqlalchemy import select

from futures_trading.trading.application import account_runtime as account_runtime_module
from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application import settlement as settlement_module
from futures_trading.trading.application import (
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.application.settlement import SettlementPosition
from futures_trading.trading.application.settlement_export import CSV_HEADERS
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import settlement_imports as imports_module
from futures_trading.trading.router import settlements as settlements_module
from futures_trading.trading.router import trading_shared

pytestmark = pytest.mark.asyncio

ADMIN_ID = 9400
OWNER_ID = 9401
OTHER_ID = 9402
ACCOUNT_ID = 94001
OTHER_ACCOUNT_ID = 94002

RAW_MARKER = "RAW-ONLY-MARKER-7f3a"
CUSTOMER_NO = "RAW-CUSTOMER-998877"

DETAIL_TEXT = f"""日期 Date：20261103
资金状况 Account Summary
客户权益 Client Equity：             1000000.00
可用资金 Fund Avail.：               900000.00
备注：{RAW_MARKER}
客户号：{CUSTOMER_NO}
持仓明细 Position Detail
| 合约 | 买/卖 | 手数 | 开仓价 |
| Instrument | B/S | Lots | Open Price |
|rb2701|买|2|3044|
"""

DETAIL_FIELDS = {
    "id",
    "account_id",
    "date",
    "source",
    "diff_summary",
    "settlement_positions",
    "imported_at",
    "sections",
    "sections_status",
    "parse_warnings",
    "exportable",
    "source_kind",
    "derived_from",
}


def _admin() -> models.WebUser:
    return models.WebUser(
        id=ADMIN_ID, username="settle-admin", password_hash="x", role="admin"
    )


def _user(user_id: int) -> models.WebUser:
    return models.WebUser(
        id=user_id, username=f"settle-{user_id}", password_hash="x", role="user"
    )


def _wire(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(trading_shared, "database", db)
    monkeypatch.setattr(settlement_module, "database", db)
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    monkeypatch.setattr(account_service_module, "database", db)
    # AccountService.list_accounts 会顺带查运行态；重定向到测试库，避免读生产库。
    monkeypatch.setattr(account_runtime_module, "database", db)


async def _seed(db: Database) -> None:
    async with db.session() as session:
        session.add_all(
            [
                models.WebUser(
                    id=ADMIN_ID, username="settle-admin", password_hash="x", role="admin"
                ),
                models.WebUser(
                    id=OWNER_ID, username="settle-owner", password_hash="x", role="user"
                ),
                models.WebUser(
                    id=OTHER_ID, username="settle-other", password_hash="x", role="user"
                ),
            ]
        )
        await session.flush()
        for account_id, owner_id in (
            (ACCOUNT_ID, OWNER_ID),
            (OTHER_ACCOUNT_ID, OTHER_ID),
        ):
            session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=owner_id,
                    name=f"settle-{account_id}",
                    broker_id="9999",
                    user_id=f"agent-{account_id}",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front=f"tcp://td-{account_id}",
                )
            )


async def _import_ctp(
    db: Database,
    source: str,
    *,
    account_id: int = ACCOUNT_ID,
    text: str = DETAIL_TEXT,
) -> int:
    parsed = settlement_module.parse_ctp_settlement(text)
    await settlement_module.import_settlement(
        date=parsed["date"],
        source=source,
        account_id=account_id,
        positions=parsed["positions"],
        equity=parsed["equity"],
        cash=parsed["cash"],
        document=settlement_module.build_ctp_document(text, parsed),
    )
    return await _settlement_id(db, account_id, source)


async def _import_snapshot(
    db: Database, source: str, *, account_id: int = ACCOUNT_ID
) -> int:
    await settlement_module.import_settlement(
        date=datetime(2026, 11, 2, 16, 0, tzinfo=UTC),
        source=source,
        account_id=account_id,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
        equity=Decimal("1000000"),
        document=settlement_module.build_document(
            positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
            equity=Decimal("1000000"),
            parse_status="snapshot_only",
        ),
    )
    return await _settlement_id(db, account_id, source)


async def _settlement_id(
    db: Database, account_id: int | None, source: str
) -> int:
    stmt = select(models.Settlement.id).where(models.Settlement.source == source)
    if account_id is None:
        stmt = stmt.where(models.Settlement.account_id.is_(None))
    else:
        stmt = stmt.where(models.Settlement.account_id == account_id)
    async with db.session() as session:
        return int((await session.execute(stmt)).scalar_one())


async def _insert_legacy(
    db: Database,
    *,
    account_id: int | None = ACCOUNT_ID,
    source: str = "legacy-manual",
    positions: list[dict[str, object]] | None,
) -> int:
    async with db.session() as session:
        row = models.Settlement(
            account_id=account_id,
            date=datetime(2026, 11, 2, 16, 0, tzinfo=UTC),
            source=source,
            diff_summary={"legacy_all_accounts": account_id is None},
            settlement_positions=positions,
        )
        session.add(row)
        await session.flush()
        return int(row.id)


def _csv_rows(payload: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(payload.decode("utf-8-sig"), newline="")))


async def test_owner_detail_whitelist_and_no_raw_leak(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    settlement_id = await _import_ctp(db, "broker")

    detail = await settlements_module.get_settlement_detail(settlement_id, _user(OWNER_ID))

    assert set(detail) == DETAIL_FIELDS
    assert {"raw_text", "raw_format", "raw_sha256", "raw_bytes"} & set(detail) == set()
    assert detail["id"] == settlement_id
    assert detail["account_id"] == ACCOUNT_ID
    assert detail["source"] == "broker"
    assert detail["source_kind"] == "formal"
    assert detail["sections_status"] == "parsed"
    assert detail["derived_from"] is None
    assert detail["exportable"] is True
    sections = detail["sections"]
    assert isinstance(sections, dict)
    assert sections["funds"]["status"] == "parsed"
    assert sections["positions"]["rows"][0]["contract"] == "rb2701"

    serialized = json.dumps(detail, ensure_ascii=False, default=str)
    assert RAW_MARKER not in serialized
    assert CUSTOMER_NO not in serialized
    assert "raw_text" not in serialized


async def test_permission_matrix_owner_other_admin_null(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    settlement_id = await _import_ctp(db, "broker")
    null_id = await _insert_legacy(db, account_id=None, positions=None)

    admin_detail = await settlements_module.get_settlement_detail(settlement_id, _admin())
    assert admin_detail["id"] == settlement_id
    owner_detail = await settlements_module.get_settlement_detail(
        settlement_id, _user(OWNER_ID)
    )
    assert owner_detail["id"] == settlement_id

    checks = (
        lambda: settlements_module.get_settlement_detail(settlement_id, _user(OTHER_ID)),
        lambda: settlements_module.get_settlement_detail(null_id, _user(OWNER_ID)),
        lambda: settlements_module.get_settlement_detail(99999999, _admin()),
        lambda: settlements_module.export_settlement_csv(settlement_id, _user(OTHER_ID)),
    )
    for check in checks:
        with pytest.raises(HTTPException) as exc:
            await check()
        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "SETTLEMENT_NOT_FOUND"

    # NULL 归属历史行仅 admin 可见（与列表 aggregate 口径一致）。
    null_detail = await settlements_module.get_settlement_detail(null_id, _admin())
    assert null_detail["account_id"] is None
    assert null_detail["sections_status"] == "legacy_missing"


async def test_snapshot_superseded_returns_404_for_detail_and_export(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    snapshot_id = await _import_snapshot(db, f"ctp:{ACCOUNT_ID}")
    await _import_ctp(db, "broker")

    checks = (
        lambda: settlements_module.get_settlement_detail(snapshot_id, _user(OWNER_ID)),
        lambda: settlements_module.export_settlement_csv(snapshot_id, _admin()),
    )
    for check in checks:
        with pytest.raises(HTTPException) as exc:
            await check()
        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "SETTLEMENT_SNAPSHOT_SUPERSEDED"


async def test_snapshot_without_formal_is_visible_and_exportable(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    snapshot_id = await _import_snapshot(db, f"ctp:{ACCOUNT_ID}")

    detail = await settlements_module.get_settlement_detail(
        snapshot_id, _user(OWNER_ID)
    )
    assert detail["source_kind"] == "snapshot"
    assert detail["sections_status"] == "snapshot_only"
    assert detail["exportable"] is True

    response = await settlements_module.export_settlement_csv(
        snapshot_id, _user(OWNER_ID)
    )
    rows = _csv_rows(response.body)
    assert [row[0] for row in rows[1:]] == ["资金状况", "持仓明细"]


async def test_form_naive_date_hides_same_cst_day_snapshot(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """表单 naive 日期（无时区）与同日快照必须落成同一 CST 自然日。"""
    await _seed(db)
    _wire(monkeypatch, db)
    await settlement_module.import_settlement(
        date=datetime(2026, 11, 3),  # 表单/JSON 常见 naive 日期
        source="broker",
        account_id=ACCOUNT_ID,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
        equity=Decimal("1000000"),
        document=settlement_module.build_document(
            positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
            equity=Decimal("1000000"),
            parse_status="raw_missing",
        ),
    )
    snapshot_id = await _import_snapshot(db, f"ctp:{ACCOUNT_ID}")

    listing = await settlements_module.list_settlements(
        _admin(), account_id=ACCOUNT_ID, limit=50
    )
    assert [row["source"] for row in listing["settlements"]] == ["broker"]

    for check in (
        lambda: settlements_module.get_settlement_detail(snapshot_id, _user(OWNER_ID)),
        lambda: settlements_module.export_settlement_csv(snapshot_id, _admin()),
    ):
        with pytest.raises(HTTPException) as exc:
            await check()
        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "SETTLEMENT_SNAPSHOT_SUPERSEDED"


async def test_json_import_without_funds_or_positions_returns_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JSON 归一化导入“无资金且无持仓”必须 422 且不落结算行（INV-S2-06）。"""
    await _seed(db)
    _wire(monkeypatch, db)
    payload = imports_module.SettlementImportIn(
        date=datetime(2026, 11, 3),
        source="broker",
        account_id=ACCOUNT_ID,
    )

    with pytest.raises(HTTPException) as exc:
        await imports_module.import_settlement_file(payload, _admin())
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "SETTLEMENT_FORMAT_UNRECOGNIZED"

    async with db.session() as session:
        count = (
            await session.execute(
                select(models.Settlement).where(models.Settlement.source == "broker")
            )
        ).scalars().all()
    assert count == []


async def test_legacy_utc_midnight_formal_hides_new_cst_snapshot(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """历史 UTC 00:00 正式单与新口径 CST 00:00 快照按 CST 自然日同日隐藏。"""
    await _seed(db)
    _wire(monkeypatch, db)
    async with db.session() as session:
        session.add(
            models.Settlement(
                account_id=ACCOUNT_ID,
                date=datetime(2026, 11, 3, 0, 0, tzinfo=UTC),
                source="broker",
                diff_summary={"ok": True},
                settlement_positions=[],
            )
        )
    snapshot_id = await _import_snapshot(db, f"ctp:{ACCOUNT_ID}")

    listing = await settlements_module.list_settlements(
        _admin(), account_id=ACCOUNT_ID, limit=50
    )
    assert [row["source"] for row in listing["settlements"]] == ["broker"]

    for check in (
        lambda: settlements_module.get_settlement_detail(snapshot_id, _user(OWNER_ID)),
        lambda: settlements_module.export_settlement_csv(snapshot_id, _admin()),
    ):
        with pytest.raises(HTTPException) as exc:
            await check()
        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "SETTLEMENT_SNAPSHOT_SUPERSEDED"


async def test_legacy_row_legacy_missing_derives_positions(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    settlement_id = await _insert_legacy(
        db,
        positions=[
            {
                "contract": "rb2701",
                "direction": "LONG",
                "quantity": "2",
                "avg_price": "3044",
            }
        ],
    )

    detail = await settlements_module.get_settlement_detail(
        settlement_id, _user(OWNER_ID)
    )
    assert detail["sections_status"] == "legacy_missing"
    assert detail["derived_from"] == "settlement_positions"
    assert detail["exportable"] is True
    sections = detail["sections"]
    assert isinstance(sections, dict)
    assert sections["positions"]["derived_from"] == "settlement_positions"
    assert sections["trades"]["status"] == "absent"

    response = await settlements_module.export_settlement_csv(
        settlement_id, _user(OWNER_ID)
    )
    rows = _csv_rows(response.body)
    assert [row[0] for row in rows[1:]] == ["持仓明细"]
    assert rows[1][3] == "rb2701"


async def test_legacy_row_without_positions_export_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    settlement_id = await _insert_legacy(db, positions=None)

    detail = await settlements_module.get_settlement_detail(
        settlement_id, _user(OWNER_ID)
    )
    assert detail["sections"] is None
    assert detail["sections_status"] == "legacy_missing"
    assert detail["exportable"] is False

    with pytest.raises(HTTPException) as exc:
        await settlements_module.export_settlement_csv(settlement_id, _user(OWNER_ID))
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "SETTLEMENT_EXPORT_EMPTY"


async def test_export_headers_bom_and_audit_without_content(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    settlement_id = await _import_ctp(db, "broker")

    response = await settlements_module.export_settlement_csv(settlement_id, _admin())

    assert isinstance(response, FastAPIResponse)
    assert response.body.startswith(b"\xef\xbb\xbf")
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="settlement-{settlement_id}-20261103.csv"'
    )
    rows = _csv_rows(response.body)
    assert rows[0] == list(CSV_HEADERS)
    assert all(len(row) == 17 for row in rows)
    body = response.body.decode("utf-8-sig")
    assert RAW_MARKER not in body
    assert CUSTOMER_NO not in body

    async with db.session() as session:
        audits = (
            await session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "settlement.export"
                )
            )
        ).scalars().all()
    assert len(audits) == 1
    audit = audits[0]
    assert audit.actor == "settle-admin"
    assert set(audit.detail) == {"settlement_id", "rows", "bytes", "actor"}
    assert audit.detail["settlement_id"] == settlement_id
    assert audit.detail["rows"] == len(rows) - 1
    assert audit.detail["bytes"] == len(response.body)
    assert RAW_MARKER not in json.dumps(audit.detail, ensure_ascii=False)


async def test_export_build_failure_returns_no_partial_and_no_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    settlement_id = await _import_ctp(db, "broker")

    def _boom(_sections: object) -> tuple[bytes, int]:
        raise RuntimeError("csv builder failed")

    monkeypatch.setattr(settlements_module, "build_settlement_csv", _boom)
    with pytest.raises(RuntimeError, match="csv builder failed"):
        await settlements_module.export_settlement_csv(settlement_id, _admin())

    async with db.session() as session:
        audits = (
            await session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "settlement.export"
                )
            )
        ).scalars().all()
    assert audits == []


async def test_detail_requires_document_absence_to_be_explicit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CSV/JSON 归一化通道无原文：状态 raw_missing，且不伪造其它板块。"""
    await _seed(db)
    _wire(monkeypatch, db)
    await settlement_module.import_settlement(
        date=datetime(2026, 11, 2, 16, 0, tzinfo=UTC),
        source="broker-json",
        account_id=ACCOUNT_ID,
        positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
        document=settlement_module.build_document(
            positions=[SettlementPosition("rb2701", "LONG", Decimal("2"))],
            parse_status="raw_missing",
        ),
    )
    settlement_id = await _settlement_id(db, ACCOUNT_ID, "broker-json")

    detail = await settlements_module.get_settlement_detail(
        settlement_id, _user(OWNER_ID)
    )
    assert detail["sections_status"] == "raw_missing"
    assert detail["derived_from"] is None
    assert detail["exportable"] is True
