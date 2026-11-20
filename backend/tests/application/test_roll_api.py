"""换月计划 API（Wave RC-G3，W-RC-R17）：权限/账号隔离/预检/幂等/状态机出口。

直接调用路由函数（测试环境无 httpx，不能使用 TestClient）验证 HTTP 契约；
未登录 401 用最小 ASGI 调用验证 Dependencies 链。业务落库用真实 PG（db
fixture），detector 的账号运行态/柜台快照/本地投影全部注入 fake，不触网、
不发单、不碰真实账号。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password
from futures_trading.common.types import Quantity
from futures_trading.trading.application import (
    roll_detector as detector,
)
from futures_trading.trading.application import roll_executor as executor
from futures_trading.trading.application import roll_service as service
from futures_trading.trading.application.account_runtime import AccountRuntimeSnapshot
from futures_trading.trading.application.broker_position_snapshot import (
    BrokerPositionSnapshot,
)
from futures_trading.trading.application.lock_guard import SNAPSHOT_OK
from futures_trading.trading.application.projections import DerivedPosition
from futures_trading.trading.application.roll_detector import OBS_RETAINED
from futures_trading.trading.domain.roll_policy import ROLL_STATUS_MANUAL_REQUIRED
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    RollLeg,
    RollPlan,
    TradeAccount,
    WebUser,
)
from futures_trading.trading.router import rolls as router_module

pytestmark = pytest.mark.asyncio

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 20, 9, 31, tzinfo=LOCAL_TZ)


@pytest.fixture
async def api_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(service, "database", db)
    monkeypatch.setattr(executor, "database", db)
    monkeypatch.setattr(detector, "database", db)
    return db


def _user(
    *, user_id: int, username: str, role: str = "user"
) -> Any:
    return SimpleNamespace(id=user_id, username=username, role=role)


async def _seed_owner(
    db: Database, *, username: str, role: str = "user"
) -> int:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role=role,
        )
        session.add(user)
        await session.flush()
        return int(user.id)


async def _seed_account(
    db: Database, *, owner_id: int, name: str, is_active: bool = True
) -> int:
    async with db.session() as session:
        account = TradeAccount(
            owner_id=owner_id,
            name=name,
            broker_id="9999",
            user_id=name,
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://x",
            trade_front="tcp://x",
            is_active=is_active,
            environment="SIM",
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _seed_plan(
    db: Database,
    *,
    plan_id: str,
    owner_id: int,
    account_id: int,
    status: str = "WAITING_EXEC_BAR",
    close_filled: str = "0",
    with_legs: bool = True,
    new_contract: str = "rb2705",
) -> None:
    async with db.session() as session:
        plan = RollPlan(
            plan_id=plan_id,
            owner_id=owner_id,
            account_id=account_id,
            symbol="rb",
            old_contract="rb2701",
            new_contract=new_contract,
            direction="LONG",
            trigger_source="validated_event",
            status=status,
            ownership_kind="STRATEGY",
            planned_qty=Decimal("5"),
            strategy_qty=Decimal("5"),
            manual_qty=Decimal("0"),
            external_qty=Decimal("0"),
            cost_unknown_qty=Decimal("0"),
            reduced_qty=Decimal("0"),
            close_filled=Decimal(close_filled),
            open_filled=Decimal("0"),
            cost_basis_source=None,
            cost_basis_price=None,
            event_ts=NOW,
            decision_ts=NOW,
            detected_at=NOW,
        )
        session.add(plan)
        await session.flush()
        if with_legs:
            session.add_all(
                [
                    RollLeg(
                        plan_id=int(plan.id),
                        leg_group="STRATEGY",
                        leg_type="CLOSE_OLD",
                        seq=0,
                        contract="rb2701",
                        direction="LONG",
                        quantity=Decimal("5"),
                        filled_qty=Decimal(close_filled),
                        status="PENDING",
                        attempts=0,
                    ),
                    RollLeg(
                        plan_id=int(plan.id),
                        leg_group="STRATEGY",
                        leg_type="OPEN_NEW",
                        seq=0,
                        contract="rb2705",
                        direction="LONG",
                        quantity=Decimal("5"),
                        filled_qty=Decimal("0"),
                        status="PENDING",
                        attempts=0,
                    ),
                ]
            )
        session.add(
            AuditLog(
                action="roll.detected",
                actor="system",
                detail={"plan_id": plan_id, "account_id": account_id},
            )
        )
        session.add(
            RiskEvent(
                rule="ROLL_MANUAL_REQUIRED",
                severity="P1",
                detail={"plan_id": plan_id, "account_id": account_id},
            )
        )
        await session.flush()


async def _count(db: Database, model: Any) -> int:
    async with db.session() as session:
        return len(list((await session.execute(select(model))).scalars()))


def _position(
    contract: str = "rb2701",
    *,
    quantity: str = "5",
    today: str = "2",
    yesterday: str = "3",
    avg: str = "3000",
) -> DerivedPosition:
    return DerivedPosition(
        instance_id="broker",
        contract=contract,
        symbol="rb",
        direction="LONG",
        quantity=Decimal(quantity),
        today_quantity=Decimal(today),
        yesterday_quantity=Decimal(yesterday),
        avg_price=Decimal(avg),
    )


def _install_manual_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    account_id: int,
    retained: bool = False,
    positions: list[DerivedPosition] | None = None,
) -> None:
    """手工预检依赖：账号运行态 + 柜台快照 + 本地投影 + 行情/上限。"""
    if retained:
        snapshot = AccountRuntimeSnapshot(
            active_ids=(),
            retained_ids=(account_id,),
            reasons={account_id: ("POSITION",)},
            known_ids=(account_id,),
        )
    else:
        snapshot = AccountRuntimeSnapshot(
            active_ids=(account_id,),
            retained_ids=(account_id,),
            known_ids=(account_id,),
        )

    class FakeRegistry:
        async def snapshot(self, *, force: bool = False) -> AccountRuntimeSnapshot:  # noqa: ARG002
            return snapshot

    async def _broker(_account_id: int) -> BrokerPositionSnapshot:
        return BrokerPositionSnapshot(
            list(positions if positions is not None else [_position()]),
            SNAPSHOT_OK,
            detail="",
        )

    async def _local(_account_id: int) -> list[DerivedPosition]:
        return []

    async def _quote_not_ready(*_args: Any) -> bool:
        return False

    async def _cap_not_configured(
        _instance_id: str | None, _symbol: str, _price: Decimal | None
    ) -> tuple[Quantity | None, str]:
        return None, "NOT_CONFIGURED"

    monkeypatch.setattr(detector, "AccountRuntimeRegistry", FakeRegistry)
    monkeypatch.setattr(detector, "read_broker_positions", _broker)
    monkeypatch.setattr(detector, "local_positions", _local)
    monkeypatch.setattr(detector, "_quote_ready_provider", _quote_not_ready)
    monkeypatch.setattr(detector, "_position_cap", _cap_not_configured)


def _patch_scope_accounts(
    monkeypatch: pytest.MonkeyPatch, mapping: dict[int, list[int]]
) -> None:
    async def _ids(owner_id: int) -> list[int]:
        return list(mapping.get(int(owner_id), []))

    # router 通过 account_scope 模块解析账号；直接替换该模块内的函数引用。
    import futures_trading.trading.router.account_scope as scope_module

    monkeypatch.setattr(scope_module, "_account_ids_for_owner", _ids)


def _detail_code(exc: HTTPException) -> str:
    detail = exc.detail
    assert isinstance(detail, dict)
    return str(detail.get("code"))


async def _asgi_status(app: Any, method: str, path: str, body: bytes = b"") -> int:
    """最小 ASGI 调用（测试环境无 httpx）。"""
    messages: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")] if body else [],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 1),
        "root_path": "",
    }
    received = False

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    return int(next(m["status"] for m in messages if m["type"] == "http.response.start"))


class TestAuthAndScope:
    async def test_unauthenticated_is_401(self) -> None:
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(router_module.router)

        assert await _asgi_status(app, "GET", "/api/rolls") == 401
        assert (
            await _asgi_status(
                app,
                "POST",
                "/api/rolls",
                b'{"account_id":1,"symbol":"rb","old_contract":"rb2701","new_contract":"rb2705"}',
            )
            == 401
        )

    async def test_list_is_owner_scoped_and_admin_needs_explicit_owner(
        self, api_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a = await _seed_owner(api_db, username="api-a")
        b = await _seed_owner(api_db, username="api-b")
        admin = await _seed_owner(api_db, username="api-admin", role="admin")
        ca = await _seed_account(api_db, owner_id=a, name="api-a-1")
        ca_retained = await _seed_account(
            api_db, owner_id=a, name="api-a-2", is_active=False
        )
        cb = await _seed_account(api_db, owner_id=b, name="api-b-1")
        await _seed_plan(api_db, plan_id="roll-a1", owner_id=a, account_id=ca)
        await _seed_plan(
            api_db, plan_id="roll-a2", owner_id=a, account_id=ca_retained
        )
        await _seed_plan(api_db, plan_id="roll-b1", owner_id=b, account_id=cb)
        _patch_scope_accounts(monkeypatch, {a: [ca, ca_retained], b: [cb], admin: []})

        result = await router_module.list_all(_user(user_id=a, username="api-a"))
        assert {row["plan_id"] for row in result["rolls"]} == {"roll-a1", "roll-a2"}
        assert result["scope"] == "self"

        # 普通用户越权 403（沿用 account_scope 既有语义）。
        with pytest.raises(HTTPException) as exc:
            await router_module.list_all(
                _user(user_id=b, username="api-b"), owner_id=a
            )
        assert exc.value.status_code == 403

        # 管理员默认只看自己；显式 owner_id 才扩围。
        empty = await router_module.list_all(
            _user(user_id=admin, username="api-admin", role="admin")
        )
        assert empty["rolls"] == []
        widened = await router_module.list_all(
            _user(user_id=admin, username="api-admin", role="admin"), owner_id=b
        )
        assert [row["plan_id"] for row in widened["rolls"]] == ["roll-b1"]

        filtered = await router_module.list_all(
            _user(user_id=a, username="api-a"), status="waiting_exec_bar"
        )
        assert {row["plan_id"] for row in filtered["rolls"]} == {"roll-a1", "roll-a2"}

        # 显式 account_id：仅该账号计划（账号隔离）。
        single = await router_module.list_all(
            _user(user_id=a, username="api-a"), account_id=ca
        )
        assert [row["plan_id"] for row in single["rolls"]] == ["roll-a1"]

        with pytest.raises(HTTPException) as exc:
            await router_module.list_all(
                _user(user_id=a, username="api-a"), status="NOT_A_STATUS"
            )
        assert exc.value.status_code == 422
        detail = exc.value.detail
        assert isinstance(detail, dict)
        assert detail["code"] == "VALIDATION_ERROR"
        assert detail["context"] == {"status": "NOT_A_STATUS"}

    async def test_detail_and_actions_reject_non_owner_as_403(
        self, api_db: Database
    ) -> None:
        a = await _seed_owner(api_db, username="api-owner")
        b = await _seed_owner(api_db, username="api-other")
        ca = await _seed_account(api_db, owner_id=a, name="api-owner-1")
        await _seed_plan(
            api_db,
            plan_id="roll-owner",
            owner_id=a,
            account_id=ca,
            status=ROLL_STATUS_MANUAL_REQUIRED,
        )
        other = _user(user_id=b, username="api-other")

        for call in (
            lambda: router_module.detail("roll-owner", other),
            lambda: router_module.retry(
                "roll-owner", router_module.RollAction(), other
            ),
            lambda: router_module.cancel(
                "roll-owner", router_module.RollAction(), other
            ),
            lambda: router_module.manual_resolve(
                "roll-owner", router_module.RollResolve(reason="已线下处理"), other
            ),
        ):
            with pytest.raises(HTTPException) as exc:
                await call()
            assert exc.value.status_code == 403
            assert _detail_code(exc.value) == service.ERROR_FORBIDDEN

        admin = _user(user_id=999, username="api-admin", role="admin")
        detail = await router_module.detail("roll-owner", admin)
        assert detail["plan_id"] == "roll-owner"

        with pytest.raises(HTTPException) as exc:
            await router_module.detail("roll-missing", admin)
        assert exc.value.status_code == 404
        assert _detail_code(exc.value) == service.ERROR_PLAN_NOT_FOUND


class TestManualCreate:
    async def test_dry_run_has_no_side_effects(
        self, api_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner = await _seed_owner(api_db, username="api-dry")
        ca = await _seed_account(api_db, owner_id=owner, name="api-dry-1")
        _install_manual_env(monkeypatch, account_id=ca)

        result = await router_module.create(
            router_module.RollCreate(
                account_id=ca,
                symbol="rb",
                old_contract="rb2701",
                new_contract="rb2705",
                dry_run=True,
            ),
            _user(user_id=owner, username="api-dry"),
        )

        assert result["dry_run"] is True
        assert result["status"] == "WAITING_EXEC_BAR"
        assert result["planned_qty"] == "5"
        assert result["legs"] and {leg["leg_type"] for leg in result["legs"]} == {
            "CLOSE_OLD",
            "OPEN_NEW",
        }
        assert result["cost_basis_source"] == "BROKER_AVG"
        assert await _count(api_db, RollPlan) == 0
        assert await _count(api_db, RollLeg) == 0
        assert await _count(api_db, AuditLog) == 0
        assert await _count(api_db, RiskEvent) == 0

    async def test_real_create_is_waiting_and_repeated_post_reuses(
        self, api_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner = await _seed_owner(api_db, username="api-real")
        ca = await _seed_account(api_db, owner_id=owner, name="api-real-1")
        _install_manual_env(monkeypatch, account_id=ca)
        payload = router_module.RollCreate(
            account_id=ca,
            symbol="rb",
            old_contract="rb2701",
            new_contract="rb2705",
            dry_run=False,
        )
        user = _user(user_id=owner, username="api-real")

        first = await router_module.create(payload, user)
        second = await router_module.create(payload, user)

        assert first["dry_run"] is False
        assert first["status"] == "WAITING_EXEC_BAR"
        assert first["reused"] is False
        assert second["plan_id"] == first["plan_id"]
        assert second["reused"] is True
        assert second["manual_required"] is False
        assert isinstance(second["reasons"], list)
        assert set(first) == set(second)
        assert await _count(api_db, RollPlan) == 1
        # rb 属 SHFE：平旧拆今仓 2 + 昨仓 3，再加开新腿。
        assert await _count(api_db, RollLeg) == 3
        async with api_db.session() as session:
            plan = (
                await session.execute(select(RollPlan))
            ).scalar_one()
            assert plan.trigger_source == "manual"
            assert plan.owner_id == owner
            assert plan.status == "WAITING_EXEC_BAR"
            audits = list(
                (
                    await session.execute(
                        select(AuditLog).where(AuditLog.action == "roll.detected")
                    )
                ).scalars()
            )
            assert len(audits) == 1
            assert audits[0].actor == "api-real"

    async def test_terminal_plan_is_not_reused_for_new_create(
        self, api_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner = await _seed_owner(api_db, username="api-retry-create")
        ca = await _seed_account(api_db, owner_id=owner, name="api-retry-create-1")
        await _seed_plan(
            api_db,
            plan_id="roll-old-terminal",
            owner_id=owner,
            account_id=ca,
            status="COMPLETED",
        )
        _install_manual_env(monkeypatch, account_id=ca)

        result = await router_module.create(
            router_module.RollCreate(
                account_id=ca,
                symbol="rb",
                old_contract="rb2701",
                new_contract="rb2705",
                dry_run=False,
            ),
            _user(user_id=owner, username="api-retry-create"),
        )

        assert result["reused"] is False
        assert result["plan_id"] != "roll-old-terminal"
        assert result["status"] == "WAITING_EXEC_BAR"
        assert await _count(api_db, RollPlan) == 2

    async def test_precheck_blocked_is_409_without_plan(
        self, api_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner = await _seed_owner(api_db, username="api-blocked")
        ca = await _seed_account(api_db, owner_id=owner, name="api-blocked-1")
        # retained 账号不自动移仓（设计 §17），手工入口同样阻断。
        _install_manual_env(monkeypatch, account_id=ca, retained=True)

        with pytest.raises(HTTPException) as exc:
            await router_module.create(
                router_module.RollCreate(
                    account_id=ca,
                    symbol="rb",
                    old_contract="rb2701",
                    new_contract="rb2705",
                    dry_run=False,
                ),
                _user(user_id=owner, username="api-blocked"),
            )

        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == service.ERROR_PRECHECK_BLOCKED
        detail = exc.value.detail
        assert isinstance(detail, dict)
        context = detail["context"]
        assert isinstance(context, dict)
        assert context["reason"] == OBS_RETAINED
        assert await _count(api_db, RollPlan) == 0

    async def test_create_rejects_other_owner_account_as_403(
        self, api_db: Database
    ) -> None:
        a = await _seed_owner(api_db, username="api-ca")
        b = await _seed_owner(api_db, username="api-cb")
        ca = await _seed_account(api_db, owner_id=a, name="api-ca-1")

        with pytest.raises(HTTPException) as exc:
            await router_module.create(
                router_module.RollCreate(
                    account_id=ca,
                    symbol="rb",
                    old_contract="rb2701",
                    new_contract="rb2705",
                    dry_run=True,
                ),
                _user(user_id=b, username="api-cb"),
            )

        assert exc.value.status_code == 403
        assert _detail_code(exc.value) == service.ERROR_FORBIDDEN


class TestActions:
    async def test_retry_only_manual_required_else_409(
        self, api_db: Database
    ) -> None:
        owner = await _seed_owner(api_db, username="api-retry")
        ca = await _seed_account(api_db, owner_id=owner, name="api-retry-1")
        await _seed_plan(
            api_db,
            plan_id="roll-retry-ok",
            owner_id=owner,
            account_id=ca,
            status=ROLL_STATUS_MANUAL_REQUIRED,
        )
        await _seed_plan(
            api_db,
            plan_id="roll-retry-bad",
            owner_id=owner,
            account_id=ca,
            status="COMPLETED",
            new_contract="rb2709",
        )
        user = _user(user_id=owner, username="api-retry")

        result = await router_module.retry(
            "roll-retry-ok", router_module.RollAction(reason="复核后重试"), user
        )
        assert result["status"] == "CLOSE_SUBMITTED"

        with pytest.raises(HTTPException) as exc:
            await router_module.retry(
                "roll-retry-bad", router_module.RollAction(), user
            )
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == service.ERROR_STATE_INVALID

        # 零腿计划（预检阻断转人工）不得重试进入执行态。
        await _seed_plan(
            api_db,
            plan_id="roll-retry-empty",
            owner_id=owner,
            account_id=ca,
            status=ROLL_STATUS_MANUAL_REQUIRED,
            with_legs=False,
            new_contract="rb2709",
        )
        with pytest.raises(HTTPException) as exc:
            await router_module.retry(
                "roll-retry-empty", router_module.RollAction(), user
            )
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == service.ERROR_STATE_INVALID

    async def test_manual_resolve_requires_reason_and_keeps_terminal(
        self, api_db: Database
    ) -> None:
        owner = await _seed_owner(api_db, username="api-resolve")
        ca = await _seed_account(api_db, owner_id=owner, name="api-resolve-1")
        await _seed_plan(
            api_db,
            plan_id="roll-resolve",
            owner_id=owner,
            account_id=ca,
            status=ROLL_STATUS_MANUAL_REQUIRED,
        )
        user = _user(user_id=owner, username="api-resolve")

        with pytest.raises(ValidationError, match="reason"):
            await service.manual_resolve_roll_plan(
                "roll-resolve",
                owner_id=owner,
                is_admin=False,
                actor="api-resolve",
                reason="   ",
            )

        result = await router_module.manual_resolve(
            "roll-resolve",
            router_module.RollResolve(reason="柜台已手工平旧"),
            user,
        )
        assert result["status"] == ROLL_STATUS_MANUAL_REQUIRED
        async with api_db.session() as session:
            actions = [
                row.action
                for row in (
                    await session.execute(select(AuditLog).order_by(AuditLog.id))
                ).scalars()
            ]
        assert "roll.manual_resolve" in actions

    async def test_cancel_only_when_close_not_submitted(
        self, api_db: Database
    ) -> None:
        owner = await _seed_owner(api_db, username="api-cancel")
        ca = await _seed_account(api_db, owner_id=owner, name="api-cancel-1")
        await _seed_plan(
            api_db, plan_id="roll-cancel-ok", owner_id=owner, account_id=ca
        )
        await _seed_plan(
            api_db,
            plan_id="roll-cancel-filled",
            owner_id=owner,
            account_id=ca,
            close_filled="1",
            new_contract="rb2709",
        )
        user = _user(user_id=owner, username="api-cancel")

        result = await router_module.cancel(
            "roll-cancel-ok", router_module.RollAction(reason="不需要移仓"), user
        )
        assert result["status"] == "CANCELLED"

        with pytest.raises(HTTPException) as exc:
            await router_module.cancel(
                "roll-cancel-filled", router_module.RollAction(), user
            )
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == service.ERROR_STATE_INVALID

        # PROTECTIVE_SUSPENDING 起旧保护单可能已撤，取消会裸仓 → 409。
        await _seed_plan(
            api_db,
            plan_id="roll-cancel-prot",
            owner_id=owner,
            account_id=ca,
            status="PROTECTIVE_SUSPENDING",
            new_contract="rb2711",
        )
        with pytest.raises(HTTPException) as exc:
            await router_module.cancel(
                "roll-cancel-prot", router_module.RollAction(), user
            )
        assert exc.value.status_code == 409
        assert _detail_code(exc.value) == service.ERROR_STATE_INVALID


class TestDetailContract:
    async def test_detail_has_legs_events_costs_and_not_applicable(
        self, api_db: Database
    ) -> None:
        owner = await _seed_owner(api_db, username="api-detail")
        ca = await _seed_account(api_db, owner_id=owner, name="api-detail-1")
        await _seed_plan(
            api_db, plan_id="roll-detail", owner_id=owner, account_id=ca
        )
        async with api_db.session() as session:
            leg = (
                await session.execute(
                    select(RollLeg).where(RollLeg.leg_type == "CLOSE_OLD")
                )
            ).scalar_one()
            leg.cost_basis_source = "BROKER_AVG"
            leg.cost_basis_price = Decimal("3000")
            await session.flush()

        detail = await router_module.detail(
            "roll-detail", _user(user_id=owner, username="api-detail")
        )

        assert detail["account_id"] == ca
        assert detail["status"] == "WAITING_EXEC_BAR"
        assert detail["cost_basis_source"] == "NOT_APPLICABLE"
        assert detail["cost_basis_price"] == "NOT_APPLICABLE"
        assert len(detail["legs"]) == 2
        by_type = {leg["leg_type"]: leg for leg in detail["legs"]}
        assert by_type["CLOSE_OLD"]["cost_basis_source"] == "BROKER_AVG"
        assert Decimal(by_type["CLOSE_OLD"]["cost_basis_price"]) == Decimal("3000")
        assert by_type["OPEN_NEW"]["cost_basis_source"] == "NOT_APPLICABLE"
        assert [event["action"] for event in detail["events"]] == ["roll.detected"]
        assert [risk["rule"] for risk in detail["risks"]] == ["ROLL_MANUAL_REQUIRED"]


async def test_router_is_registered() -> None:
    """api_dashboard 必须注册换月路由；未登录 401 由路由依赖链验证。"""
    from futures_trading.processes import api_dashboard

    paths = {
        path
        for path in api_dashboard.app.openapi()["paths"]
        if path.startswith("/api/rolls")
    }
    assert paths == {
        "/api/rolls",
        "/api/rolls/{plan_id}",
        "/api/rolls/{plan_id}/retry",
        "/api/rolls/{plan_id}/manual-resolve",
        "/api/rolls/{plan_id}/cancel",
    }
