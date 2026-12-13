"""交易路由：结算聚合、筛选与导入契约用例。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from futures_trading.trading.application.account import service as account_service_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import settlement_imports as imports_module
from futures_trading.trading.router import settlements as settlements_module
from futures_trading.trading.router import trading_shared

from ._trading_router_support import (
    _admin,
)
from ._trading_router_support import (
    trading_db as trading_db,
)

pytestmark = pytest.mark.asyncio


class TestSettlementAggregateScope:
    """R-17.3：本人 aggregate 总视图；admin 全量仍显式；不泄露他人。"""

    async def _seed(self, db: Database) -> None:
        async with db.session() as session:
            for user_id in (9101, 9102):
                session.add(
                    models.WebUser(
                        id=user_id,
                        username=f"settle-user-{user_id}",
                        password_hash="x",
                        role="user",
                    )
                )
            await session.flush()
            session.add_all(
                [
                    models.TradeAccount(
                        id=910,
                        owner_id=9101,
                        name="acct-910",
                        broker_id="9999",
                        user_id="u-910",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-910",
                        is_active=True,
                    ),
                    # 停用/历史账号：本人总视图必须仍能列出其结算记录。
                    models.TradeAccount(
                        id=911,
                        owner_id=9101,
                        name="acct-911",
                        broker_id="9999",
                        user_id="u-911",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-911",
                        is_active=False,
                    ),
                    models.TradeAccount(
                        id=912,
                        owner_id=9102,
                        name="acct-912",
                        broker_id="9999",
                        user_id="u-912",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-912",
                        is_active=True,
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    models.Settlement(
                        account_id=910,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source="ctp:910",
                        diff_summary={"ok": True},
                    ),
                    models.Settlement(
                        account_id=911,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source="ctp:911",
                        diff_summary={"ok": True},
                    ),
                    models.Settlement(
                        account_id=912,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source="ctp:912",
                        diff_summary={"ok": True},
                    ),
                    # 账号已删/无法归属的历史行（FK SET NULL 后的形态）。
                    models.Settlement(
                        account_id=None,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source="legacy",
                        diff_summary={"legacy_all_accounts": True},
                    ),
                ]
            )

    async def test_normal_user_aggregate_covers_all_own_accounts(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=9101, username="settle-user-9101", password_hash="x", role="user")

        result = await settlements_module.list_settlements(user_a, aggregate=True, limit=50)

        assert result["aggregate"] is True
        assert result["scope"] == "self"
        assert result["account_id"] is None
        assert result["owner_id"] == 9101
        by_source = {row["source"]: row for row in result["settlements"]}
        # 本人两个账号（含停用历史账号）；不含他人与 NULL 归属历史行。
        assert set(by_source) == {"ctp:910", "ctp:911"}
        assert by_source["ctp:910"]["account_id"] == 910
        assert by_source["ctp:910"]["account_name"] == "acct-910"
        assert by_source["ctp:911"]["account_name"] == "acct-911"

    async def test_normal_user_aggregate_rejects_other_scope(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=9101, username="settle-user-9101", password_hash="x", role="user")

        with pytest.raises(HTTPException) as exc:
            await settlements_module.list_settlements(user_a, aggregate=True, account_id=910, limit=50)
        assert exc.value.status_code == 422

        with pytest.raises(HTTPException) as exc:
            await settlements_module.list_settlements(user_a, aggregate=True, owner_id=9102, limit=50)
        assert exc.value.status_code == 403

    async def test_admin_aggregate_excludes_legacy_null_row(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        result = await settlements_module.list_settlements(_admin(), aggregate=True, limit=50)
        assert result["scope"] == "aggregate"
        by_source = {row["source"]: row for row in result["settlements"]}
        # NULL 归属历史行对 admin 全量也不可见。
        assert set(by_source) == {"ctp:910", "ctp:911", "ctp:912"}
        assert by_source["ctp:912"]["account_name"] == "acct-912"
        assert all(row["account_id"] is not None for row in result["settlements"])

    async def test_admin_owner_filter_unchanged(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)

        result = await settlements_module.list_settlements(_admin(), owner_id=9102, limit=50)
        assert [row["source"] for row in result["settlements"]] == ["ctp:912"]


class TestSettlementListFilters:
    """结算列表：日期过滤、分页、正式单优先（同账号同日隐藏自动快照）。"""

    async def _seed(self, db: Database) -> None:
        cst = ZoneInfo("Asia/Shanghai")

        def day(month: int, day_of_month: int) -> datetime:
            return datetime(2026, month, day_of_month, tzinfo=cst)

        async with db.session() as session:
            session.add_all(
                [
                    models.WebUser(id=9201, username="settle-owner-9201", password_hash="x", role="user"),
                    models.WebUser(id=9202, username="settle-owner-9202", password_hash="x", role="user"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    models.TradeAccount(
                        id=920,
                        owner_id=9201,
                        name="acct-920",
                        broker_id="9999",
                        user_id="u-920",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-920",
                    ),
                    # 同一 owner 的第二个账号：用于验证不同账号同日互不隐藏。
                    models.TradeAccount(
                        id=921,
                        owner_id=9201,
                        name="acct-921",
                        broker_id="9999",
                        user_id="u-921",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-921",
                    ),
                    # 他人账号：普通用户 aggregate 不得越权看到。
                    models.TradeAccount(
                        id=922,
                        owner_id=9202,
                        name="acct-922",
                        broker_id="9999",
                        user_id="u-922",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-922",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    # 920：11-02 同时有正式单与自动快照 → 快照必须隐藏。
                    models.Settlement(
                        account_id=920,
                        date=day(11, 2),
                        source="simnow",
                        diff_summary={"ok": True},
                    ),
                    models.Settlement(
                        account_id=920,
                        date=day(11, 2),
                        source="ctp:920",
                        diff_summary={"snapshot": True},
                    ),
                    # 920：其他日仅快照（无正式单）→ 可见。
                    models.Settlement(
                        account_id=920,
                        date=day(11, 3),
                        source="ctp:920",
                        diff_summary={"snapshot": True},
                    ),
                    models.Settlement(
                        account_id=920,
                        date=day(11, 1),
                        source="ctp:920",
                        diff_summary={"snapshot": True},
                    ),
                    # 921：与 920 同一天只有快照 → 不因 920 的正式单被隐藏。
                    models.Settlement(
                        account_id=921,
                        date=day(11, 2),
                        source="ctp:921",
                        diff_summary={"snapshot": True},
                    ),
                    models.Settlement(
                        account_id=921,
                        date=day(11, 3),
                        source="broker",
                        diff_summary={"ok": True},
                    ),
                    # 他人账号记录。
                    models.Settlement(
                        account_id=922,
                        date=day(11, 2),
                        source="ctp:922",
                        diff_summary={"snapshot": True},
                    ),
                ]
            )

    async def test_formal_settlement_hides_same_account_snapshot(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        result = await settlements_module.list_settlements(_admin(), account_id=920, limit=50)
        # 11-02 只保留正式单；同日快照被隐藏（11-01/11-03 无正式单仍可见）。
        assert [row["source"] for row in result["settlements"]] == [
            "ctp:920",
            "simnow",
            "ctp:920",
        ]
        assert result["total"] == 3
        async with trading_db.session() as session:
            from sqlalchemy import func, select

            count = (
                await session.execute(
                    select(func.count()).select_from(models.Settlement).where(models.Settlement.account_id == 920)
                )
            ).scalar_one()
        assert count == 4  # 快照行未被删除

    async def test_snapshot_visible_without_formal_and_cross_account(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        result = await settlements_module.list_settlements(_admin(), account_id=921, limit=50)
        sources = {row["source"] for row in result["settlements"]}
        # 921 同日无正式单 → 快照可见；920 的正式单不影响它。
        assert sources == {"ctp:921", "broker"}

    async def test_pagination_total_page_limit(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        first = await settlements_module.list_settlements(_admin(), account_id=920, page=1, limit=2)
        assert first["total"] == 3
        assert first["page"] == 1
        assert first["limit"] == 2
        assert [row["source"] for row in first["settlements"]] == ["ctp:920", "simnow"]

        second = await settlements_module.list_settlements(_admin(), account_id=920, page=2, limit=2)
        assert second["total"] == 3
        assert [row["source"] for row in second["settlements"]] == ["ctp:920"]

    async def test_date_filter_inclusive_cst(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        single = await settlements_module.list_settlements(
            _admin(),
            account_id=921,
            start_date=date(2026, 11, 2),
            end_date=date(2026, 11, 2),
        )
        assert [row["source"] for row in single["settlements"]] == ["ctp:921"]
        assert single["total"] == 1

        open_end = await settlements_module.list_settlements(_admin(), account_id=921, start_date=date(2026, 11, 3))
        assert [row["source"] for row in open_end["settlements"]] == ["broker"]

    async def test_start_after_end_returns_422(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import HTTPException

        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        with pytest.raises(HTTPException) as exc:
            await settlements_module.list_settlements(
                _admin(),
                account_id=920,
                start_date=date(2026, 11, 3),
                end_date=date(2026, 11, 2),
            )
        assert exc.value.status_code == 422
        assert "起始日期不能晚于结束日期" in str(exc.value.detail)

    async def test_normal_user_aggregate_scope_unchanged_and_filtered(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user = models.WebUser(id=9201, username="settle-owner-9201", password_hash="x", role="user")

        result = await settlements_module.list_settlements(user, aggregate=True, page=1, limit=50)
        assert result["aggregate"] is True
        assert result["scope"] == "self"
        assert result["owner_id"] == 9201
        # 本人两账号（920/921），不含他人 922；同日快照按正式单过滤仍生效。
        assert result["total"] == 5
        assert {row["account_id"] for row in result["settlements"]} == {920, 921}
        assert "ctp:922" not in {row["source"] for row in result["settlements"]}


class TestSettlementImportContract:
    """新导入强制 account_id；历史 NULL 结算行不再读取/展示。"""

    async def test_manual_import_models_require_account_id(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            imports_module.SettlementImportIn(date=datetime.now(UTC), source="manual")
        with pytest.raises(ValidationError):
            imports_module.SettlementCtpIn(text="anything")
        with pytest.raises(ValidationError):
            imports_module.SettlementCsvIn(text="contract,direction\nrb2701,LONG\n")

    async def test_legacy_null_settlement_hidden_even_in_unscoped_read(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with trading_db.session() as session:
            session.add(
                models.TradeAccount(
                    id=701,
                    name="legacy-account",
                    broker_id="9999",
                    user_id="legacy-701",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front="tcp://td",
                )
            )
            await session.flush()
            session.add(
                models.Settlement(
                    account_id=None,
                    date=datetime(2026, 11, 2, tzinfo=UTC),
                    source="legacy-manual",
                    diff_summary={"legacy_all_accounts": True},
                )
            )
            session.add(
                models.Settlement(
                    account_id=701,
                    date=datetime(2026, 11, 2, tzinfo=UTC),
                    source="ctp:701",
                    diff_summary={"ok": True},
                )
            )
        monkeypatch.setattr(trading_shared, "database", trading_db)
        scoped = await settlements_module.list_settlements(_admin(), account_id=701, limit=50)
        assert [row["source"] for row in scoped["settlements"]] == ["ctp:701"]
        unscoped = await settlements_module.list_settlements(_admin(), account_id=None, aggregate=True, limit=50)
        assert {row["source"] for row in unscoped["settlements"]} == {"ctp:701"}
