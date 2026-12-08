"""保护单路由（W12-B1-C07/C08/C09）：HTTP 状态码与错误码映射。

直接调用路由函数（测试环境无 httpx）；断言 ``HTTPException.detail`` 的
``code`` 与契约 §8.1.6 一致，并确认失败时数据库值不变。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.application.risk_protection import query as protective_query
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    ProtectiveOrder,
    Trade,
    TradeAccount,
    WebUser,
)
from futures_trading.trading.router import account_scope as account_scope_module
from futures_trading.trading.router import protective_orders as router_module
from tests.support.protective import patch_protective_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def router_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_protective_database(monkeypatch, db)
    # 列表路由经 resolve_account_scope(db=database) 与 account_scope 解析账号；
    # 两处都指向测试库，避免命中生产全局 database。
    monkeypatch.setattr(router_module, "database", db)

    async def _account_ids(owner_id: int) -> list[int]:
        async with db.session() as session:
            rows = (
                await session.execute(
                    select(TradeAccount.id).where(TradeAccount.owner_id == owner_id)
                )
            ).scalars().all()
        return [int(row) for row in rows]

    monkeypatch.setattr(account_scope_module, "_account_ids_for_owner", _account_ids)

    async def _snapshot(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
        return [
            {"InstrumentID": "rb2701", "PosiDirection": "2", "Position": "2"}
        ], service.SNAPSHOT_OK, ""

    monkeypatch.setattr(protective_query, "_broker_position_snapshot", _snapshot)
    return db


async def _seed(db: Database) -> tuple[WebUser, WebUser, int, int]:
    async with db.session() as session:
        a = WebUser(username="po-router-a", password_hash=hash_password("password8"), role="user")
        b = WebUser(username="po-router-b", password_hash=hash_password("password8"), role="user")
        session.add_all([a, b])
        await session.flush()
        ca = TradeAccount(
            owner_id=a.id, name="router-A", broker_id="9999", user_id="po-router-a",
            encrypted_password="x", app_id="", encrypted_auth_code="",
            md_front="tcp://a", trade_front="tcp://a",
        )
        cb = TradeAccount(
            owner_id=b.id, name="router-B", broker_id="9999", user_id="po-router-b",
            encrypted_password="x", app_id="", encrypted_auth_code="",
            md_front="tcp://b", trade_front="tcp://b",
        )
        session.add_all([ca, cb])
        await session.flush()
        order = Order(
            order_id="po-router-open", idempotency_key="po-router-open",
            account_id=ca.id, instance_id="manual", contract="rb2701", symbol="rb",
            direction="LONG", offset="OPEN", quantity=Decimal("2"),
            price_type="LIMIT", limit_price=Decimal("3100"), status="FILLED",
            filled_quantity=Decimal("2"),
        )
        session.add(order)
        await session.flush()
        session.add(
            Trade(
                order_pk=order.id, account_id=ca.id, quantity=Decimal("2"),
                price=Decimal("3100"), trade_id="PO-R-T1",
                ts=datetime(2026, 11, 9, tzinfo=UTC),
            )
        )
        await session.flush()
        # 直接从 identity map 取已持久化对象，避免 detached 属性访问问题。
        return a, b, int(ca.id), int(cb.id)


def _payload(**overrides: Any) -> router_module.ProtectiveCreate:
    values: dict[str, Any] = {
        "account_id": 0,
        "contract": "rb2701",
        "symbol": "rb",
        "position_direction": "LONG",
        "kind": "STOP_LOSS",
        "trigger_price": Decimal("3000"),
        "quantity": Decimal("1"),
    }
    values.update(overrides)
    return router_module.ProtectiveCreate(**values)


def _detail_code(exc: HTTPException) -> str:
    detail = exc.detail
    assert isinstance(detail, dict)
    return str(detail.get("code"))


class TestCreateContract:
    async def test_no_position_is_409(
        self, router_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a, _b, ca, _cb = await _seed(router_db)

        async def _empty(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
            return [], service.SNAPSHOT_OK, ""

        monkeypatch.setattr(protective_query, "_broker_position_snapshot", _empty)
        with pytest.raises(HTTPException) as exc:
            await router_module.create(_payload(account_id=ca), a)
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == "NO_POSITION"

    async def test_snapshot_unavailable_is_404(
        self, router_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a, _b, ca, _cb = await _seed(router_db)

        async def _stale(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
            return [], service.SNAPSHOT_STALE, "快照已过期"

        monkeypatch.setattr(protective_query, "_broker_position_snapshot", _stale)
        with pytest.raises(HTTPException) as exc:
            await router_module.create(_payload(account_id=ca), a)
        assert exc.value.status_code == 404
        assert _detail_code(exc.value) == "POSITION_UNAVAILABLE"

    async def test_unaligned_tick_is_422(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        with pytest.raises(HTTPException) as exc:
            await router_module.create(
                _payload(account_id=ca, trigger_price=Decimal("3000.5")), a
            )
        assert exc.value.status_code == 422
        assert _detail_code(exc.value) == "PRICE_NOT_ALIGNED_TICK"

    async def test_trailing_deprecated_is_422(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        with pytest.raises(HTTPException) as exc:
            await router_module.create(
                _payload(
                    account_id=ca,
                    trailing_mode="TICKS",
                    trail_distance=Decimal("10"),
                ),
                a,
            )
        assert exc.value.status_code == 422
        assert _detail_code(exc.value) == "TRAILING_DEPRECATED"

    async def test_other_owner_account_is_404(self, router_db: Database) -> None:
        a, _b, _ca, cb = await _seed(router_db)
        with pytest.raises(HTTPException) as exc:
            await router_module.create(_payload(account_id=cb), a)
        assert exc.value.status_code == 404
        assert isinstance(exc.value.detail, str)

    async def test_symbol_contract_mismatch_is_422(self, router_db: Database) -> None:
        """symbol 必须由 contract 推导；客户端伪造 symbol 一律 422。"""
        a, _b, ca, _cb = await _seed(router_db)
        with pytest.raises(HTTPException) as exc:
            await router_module.create(
                _payload(account_id=ca, contract="rb2701", symbol="au"), a
            )
        assert exc.value.status_code == 422
        assert "symbol" in str(exc.value.detail)


class TestPatchContract:
    async def test_non_armed_is_409(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        created = await router_module.create(_payload(account_id=ca), a)
        async with router_db.session() as session:
            row = await session.get(ProtectiveOrder, created["id"])
            assert row is not None
            row.status = "CANCELLED"
        with pytest.raises(HTTPException) as exc:
            await router_module.patch(
                created["id"],
                router_module.ProtectivePatch(trigger_price=Decimal("3010")),
                a,
            )
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == "PROTECTIVE_NOT_ARMED"

    async def test_patch_success_reads_back(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        created = await router_module.create(_payload(account_id=ca), a)
        updated = await router_module.patch(
            created["id"],
            router_module.ProtectivePatch(trigger_price=Decimal("3010")),
            a,
        )
        assert updated["trigger_price"] == "3010"

    async def test_view_exposes_roll_migration_fields(self, router_db: Database) -> None:
        """设计 §8/§14.4：普通单两字段为 None，换月迁移单回传计划与旧单 id。"""
        a, _b, ca, _cb = await _seed(router_db)
        created = await router_module.create(_payload(account_id=ca), a)
        assert created["roll_plan_id"] is None
        assert created["roll_source_protective_id"] is None

        async with router_db.session() as session:
            row = await session.get(ProtectiveOrder, created["id"])
            assert row is not None
            row.roll_plan_id = "roll-router-0001"
            row.roll_source_protective_id = row.protective_id

        updated = await router_module.patch(
            created["id"],
            router_module.ProtectivePatch(trigger_price=Decimal("3010")),
            a,
        )
        assert updated["roll_plan_id"] == "roll-router-0001"
        assert updated["roll_source_protective_id"] == created["protective_id"]


class TestStrategyManagedGuard:
    """C08/C09：策略维护单在 API 层锁死，手工单不受影响。"""

    async def test_patch_strategy_managed_is_409(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        created = await router_module.create(_payload(account_id=ca), a)
        async with router_db.session() as session:
            row = await session.get(ProtectiveOrder, created["id"])
            assert row is not None
            row.instance_id = "strat-rb-1"
        with pytest.raises(HTTPException) as exc:
            await router_module.patch(
                created["id"],
                router_module.ProtectivePatch(trigger_price=Decimal("3010")),
                a,
            )
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == "PROTECTIVE_STRATEGY_MANAGED"
        detail = exc.value.detail
        assert isinstance(detail, dict)
        assert detail["context"]["instance_ids"] == ["strat-rb-1"]
        async with router_db.session() as session:
            db_row = await session.get(ProtectiveOrder, created["id"])
            assert db_row is not None
            assert db_row.trigger_price == Decimal("3000")

    async def test_manual_still_updates(self, router_db: Database) -> None:
        """对照：手工单（instance_id 为空）仍可改价。"""
        a, _b, ca, _cb = await _seed(router_db)
        created = await router_module.create(_payload(account_id=ca), a)
        assert created["instance_id"] is None
        updated = await router_module.patch(
            created["id"],
            router_module.ProtectivePatch(trigger_price=Decimal("3010")),
            a,
        )
        assert updated["trigger_price"] == "3010"

    async def test_oco_mixed_group_is_409(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        await router_module.create(
            _payload(account_id=ca, oco_group="oco-mixed"), a
        )
        await router_module.create(
            _payload(
                account_id=ca,
                kind="TAKE_PROFIT",
                trigger_price=Decimal("3200"),
                oco_group="oco-mixed",
            ),
            a,
        )
        async with router_db.session() as session:
            take_row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.oco_group == "oco-mixed",
                        ProtectiveOrder.kind == "TAKE_PROFIT",
                    )
                )
            ).scalar_one()
            take_row.instance_id = "strat-oco"
        with pytest.raises(HTTPException) as exc:
            await router_module.patch_oco(
                "oco-mixed",
                router_module.OcoPatch(
                    stop_loss_price="3010", take_profit_price="3190"
                ),
                a,
            )
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == "PROTECTIVE_STRATEGY_MANAGED"
        detail = exc.value.detail
        assert isinstance(detail, dict)
        assert detail["context"]["oco_group"] == "oco-mixed"
        async with router_db.session() as session:
            rows = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.oco_group == "oco-mixed"
                    )
                )
            ).scalars().all()
        assert {row.kind: row.trigger_price for row in rows} == {
            "STOP_LOSS": Decimal("3000"),
            "TAKE_PROFIT": Decimal("3200"),
        }


class TestOcoContract:
    async def test_oco_success_shape(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        stop = await router_module.create(_payload(account_id=ca), a)
        take = await router_module.create(
            _payload(
                account_id=ca,
                kind="TAKE_PROFIT",
                trigger_price=Decimal("3200"),
                oco_group="oco-router",
            ),
            a,
        )
        async with router_db.session() as session:
            stop_row = await session.get(ProtectiveOrder, stop["id"])
            assert stop_row is not None
            stop_row.oco_group = "oco-router"
        result = await router_module.patch_oco(
            "oco-router",
            router_module.OcoPatch(
                stop_loss_price="3010", take_profit_price="3190"
            ),
            a,
        )
        assert result["oco_group"] == "oco-router"
        assert {row["kind"] for row in result["legs"]} == {"STOP_LOSS", "TAKE_PROFIT"}
        prices = {row["kind"]: row["trigger_price"] for row in result["legs"]}
        assert prices == {"STOP_LOSS": "3010", "TAKE_PROFIT": "3190"}
        assert take["oco_group"] == "oco-router"

    async def test_oco_other_owner_is_404(self, router_db: Database) -> None:
        a, b, ca, _cb = await _seed(router_db)
        await router_module.create(
            _payload(account_id=ca, oco_group="oco-own"), a
        )
        with pytest.raises(HTTPException) as exc:
            await router_module.patch_oco(
                "oco-own",
                router_module.OcoPatch(stop_loss_price="2990"),
                b,
            )
        assert exc.value.status_code == 404
        assert _detail_code(exc.value) == "OCO_NOT_FOUND"

    async def test_oco_empty_payload_is_422(self, router_db: Database) -> None:
        a, _b, _ca, _cb = await _seed(router_db)
        with pytest.raises(HTTPException) as exc:
            await router_module.patch_oco("oco-any", router_module.OcoPatch(), a)
        assert exc.value.status_code == 422
        assert _detail_code(exc.value) == "OCO_NO_CHANGE"

    async def test_oco_invalid_price_format_is_422(self, router_db: Database) -> None:
        a, _b, _ca, _cb = await _seed(router_db)
        with pytest.raises(HTTPException) as exc:
            await router_module.patch_oco(
                "oco-any", router_module.OcoPatch(stop_loss_price="abc"), a
            )
        assert exc.value.status_code == 422
        assert _detail_code(exc.value) == "OCO_PRICE_INVALID"

    async def test_oco_non_armed_rolls_back(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        stop = await router_module.create(
            _payload(account_id=ca, oco_group="oco-rb"), a
        )
        await router_module.create(
            _payload(
                account_id=ca,
                kind="TAKE_PROFIT",
                trigger_price=Decimal("3200"),
                oco_group="oco-rb",
            ),
            a,
        )
        async with router_db.session() as session:
            take_row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.oco_group == "oco-rb",
                        ProtectiveOrder.kind == "TAKE_PROFIT",
                    )
                )
            ).scalar_one()
            take_row.status = "CANCELLED"
        with pytest.raises(HTTPException) as exc:
            await router_module.patch_oco(
                "oco-rb",
                router_module.OcoPatch(
                    stop_loss_price="3010", take_profit_price="3190"
                ),
                a,
            )
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == "OCO_NOT_EDITABLE"
        async with router_db.session() as session:
            stop_row = await session.get(ProtectiveOrder, stop["id"])
            assert stop_row is not None
            assert stop_row.trigger_price == Decimal("3000")


async def _asgi_get_status(app: Any, path: str, query: str) -> int:
    """最小 ASGI GET（测试环境无 httpx）：用于触发 FastAPI Query 参数校验。"""
    messages: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 1),
        "root_path": "",
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    return int(next(m["status"] for m in messages if m["type"] == "http.response.start"))


def _app_with_user(user: WebUser) -> Any:
    from fastapi import FastAPI

    from futures_trading.trading.router.auth import get_current_user

    app = FastAPI()
    app.include_router(router_module.router)
    app.dependency_overrides[get_current_user] = lambda: user
    return app


class TestListContract:
    """R-26 F-116/F-117：列表 kind/oco_group 过滤、分页 total 与参数校验。"""

    async def test_list_returns_total_page_and_limit(self, router_db: Database) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        await router_module.create(_payload(account_id=ca), a)
        await router_module.create(
            _payload(
                account_id=ca, kind="TAKE_PROFIT", trigger_price=Decimal("3200")
            ),
            a,
        )
        await router_module.create(
            _payload(account_id=ca, trigger_price=Decimal("2990")), a
        )
        first = await router_module.list_all(a, account_id=ca, page=1, limit=2)
        assert first["total"] == 3
        assert first["page"] == 1
        assert first["limit"] == 2
        assert len(first["protective_orders"]) == 2
        second = await router_module.list_all(a, account_id=ca, page=2, limit=2)
        assert second["total"] == 3
        assert len(second["protective_orders"]) == 1
        ids = [
            row["id"]
            for page in (first, second)
            for row in page["protective_orders"]
        ]
        assert len(ids) == len(set(ids)) == 3

    async def test_list_passes_kind_and_oco_group_to_filter(
        self, router_db: Database
    ) -> None:
        a, _b, ca, _cb = await _seed(router_db)
        await router_module.create(_payload(account_id=ca), a)
        take = await router_module.create(
            _payload(
                account_id=ca,
                kind="TAKE_PROFIT",
                trigger_price=Decimal("3200"),
                oco_group="oco-list",
            ),
            a,
        )
        await router_module.create(
            _payload(
                account_id=ca, trigger_price=Decimal("2990"), oco_group="oco-list"
            ),
            a,
        )
        await router_module.create(
            _payload(
                account_id=ca, kind="TAKE_PROFIT", trigger_price=Decimal("3190")
            ),
            a,
        )

        stops = await router_module.list_all(a, account_id=ca, kind="STOP_LOSS")
        assert stops["total"] == 2
        assert {row["kind"] for row in stops["protective_orders"]} == {"STOP_LOSS"}

        grouped = await router_module.list_all(
            a, account_id=ca, oco_group="oco-list"
        )
        assert grouped["total"] == 2
        assert {row["oco_group"] for row in grouped["protective_orders"]} == {
            "oco-list"
        }

        combo = await router_module.list_all(
            a, account_id=ca, kind="TAKE_PROFIT", oco_group="oco-list"
        )
        assert combo["total"] == 1
        assert combo["protective_orders"][0]["id"] == take["id"]

        missing = await router_module.list_all(
            a, account_id=ca, oco_group="oco-missing"
        )
        assert missing["total"] == 0
        assert missing["protective_orders"] == []

    async def test_list_oco_group_is_owner_scoped(self, router_db: Database) -> None:
        a, b, ca, _cb = await _seed(router_db)
        await router_module.create(
            _payload(account_id=ca, oco_group="oco-own"), a
        )
        own = await router_module.list_all(a, oco_group="oco-own")
        assert own["total"] == 1
        # 查他人 OCO 组返回空集，不泄露存在性。
        other = await router_module.list_all(b, oco_group="oco-own")
        assert other["total"] == 0
        assert other["protective_orders"] == []
        with pytest.raises(HTTPException) as exc:
            await router_module.list_all(b, account_id=ca)
        assert exc.value.status_code == 404

    async def test_list_reads_back_quantity_after_sync(
        self, router_db: Database
    ) -> None:
        """B-020：缩量后列表读回数据库中的新 quantity（无前端/契约变更）。"""
        a, _b, ca, _cb = await _seed(router_db)
        async with router_db.session() as session:
            session.add(
                ProtectiveOrder(
                    protective_id="po-router-sync",
                    owner_id=a.id,
                    account_id=ca,
                    contract="rb2701",
                    symbol="rb",
                    position_direction="LONG",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("3000"),
                    trigger_when="LTE",
                    quantity=Decimal("3"),
                    status="ARMED",
                    created_by="manual",
                    created_at=datetime(2026, 11, 9, tzinfo=UTC),
                    updated_at=datetime(2026, 11, 9, tzinfo=UTC),
                )
            )
        now = datetime.now(UTC)
        async with router_db.session() as session:
            await service.sync_armed_protective_quantities(
                session,
                account_id=ca,
                scope_totals={("rb2701", "LONG"): Decimal("2")},
                source=service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
                now=now,
                snapshot_at=now,
            )

        listed = await router_module.list_all(a, account_id=ca)
        rows = {
            item["protective_id"]: item
            for item in listed["protective_orders"]
        }
        assert Decimal(rows["po-router-sync"]["quantity"]) == Decimal("2")
        assert rows["po-router-sync"]["status"] == "ARMED"

    async def test_list_invalid_kind_is_422(self, router_db: Database) -> None:
        a, _b, _ca, _cb = await _seed(router_db)
        app = _app_with_user(a)
        assert (
            await _asgi_get_status(
                app, "/api/protective-orders", "kind=BOGUS"
            )
            == 422
        )

    async def test_list_empty_oco_group_is_422(self, router_db: Database) -> None:
        a, _b, _ca, _cb = await _seed(router_db)
        app = _app_with_user(a)
        assert (
            await _asgi_get_status(
                app, "/api/protective-orders", "oco_group="
            )
            == 422
        )
