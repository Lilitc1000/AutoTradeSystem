"""策略契约（C10–C15）与 R-10 配置/启动冻结。

直接用路由/服务函数（项目同类测试风格，不绕 HTTP 栈）；错误体按
§8.1.1 断言 ``detail={code,message,context}``。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select

from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password
from futures_trading.trading.application import strategy as strategy_service
from futures_trading.trading.application.risk_protection import margin_risk as mr
from futures_trading.trading.application.strategy import catalog as strategy_catalog
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import strategies
from tests.support.strategy_db import code_contract_kwargs, patch_strategy_service_db

pytestmark = pytest.mark.asyncio

CODE_V1 = """
from futures_trading.strategy_sdk import Strategy, CodeContext, Bar

class Demo(Strategy):
    name = "demo"
    supported_intervals = ("15m",)
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        pass
"""

CODE_V2 = CODE_V1.replace('name = "demo"', 'name = "demo-v2"')

# 这些用例聚焦绑定/版本/风险冻结；部分用例会直接改写版本行，
# 用本 PLAN 恢复到可运行的 CODE 快照。
_RUNTIME_PLAN: dict[str, object] = {
    "schema_version": 1,
    "source": "custom_code",
    "universe": {"mode": "symbols", "symbols": ["rb"]},
    "timeframes": {"execution": "1m", "evaluation": ["15m"]},
    "rules": [
        {
            "id": "demo",
            "name": "示例",
            "summary": "示例规则",
            "execution": {"timeframe": "1m", "mode": "next_open"},
        }
    ],
}


@pytest.fixture
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_strategy_service_db(monkeypatch, db)
    return db


async def _seed_user(
    db: Database,
    username: str,
    *,
    role: str = "user",
    live_enabled: bool = False,
) -> models.WebUser:
    async with db.session() as session:
        user = models.WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role=role,
            live_enabled=live_enabled,
        )
        session.add(user)
        await session.flush()
        return user


def _user_view(user: models.WebUser) -> SimpleNamespace:
    return SimpleNamespace(
        id=int(user.id),
        role=user.role,
        live_enabled=bool(user.live_enabled),
        username=user.username,
    )


async def _seed_account(db: Database, owner_id: int, account_id: int = 901) -> None:
    async with db.session() as session:
        session.add(
            models.TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"acct-{account_id}",
                broker_id="9999",
                environment="SIM",
                user_id=f"u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=True,
            )
        )


async def _mark_code(db: Database, strategy_id: str, version: int) -> None:
    """把测试版本恢复为可运行 CODE 快照（部分用例直接改写版本行）。"""
    pk = await _strategy_pk(db, strategy_id)
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == pk,
                    models.StrategyVersion.version == version,
                )
            )
        ).scalar_one()
        row.kind = "CODE"
        row.plan = dict(_RUNTIME_PLAN)
        row.plan_schema_version = 1
        row.plan_hash = "a" * 64


async def _create_strategy(
    user: models.WebUser,
    *,
    params: dict[str, object] | None = None,
    params_schema: dict[str, object] | None = None,
) -> dict[str, object]:
    result = await strategy_service.create_strategy(
        name=f"stg-{user.username}",
        **code_contract_kwargs(CODE_V1),
        params_schema=params_schema,
        params=params,
        owner_id=int(user.id),
        is_admin=False,
        actor_name=user.username,
    )
    await _mark_code(
        strategy_catalog.database, str(result["strategy_id"]), 1
    )
    return result


async def _strategy_pk(db: Database, strategy_id: str) -> int:
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.Strategy).where(
                    models.Strategy.strategy_id == strategy_id
                )
            )
        ).scalar_one()
        return int(row.id)


async def _instance_row(db: Database, instance_id: str) -> models.StrategyInstance:
    async with db.session() as session:
        return (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one()


async def _audit_count(db: Database, action: str) -> int:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.AuditLog).where(models.AuditLog.action == action)
            )
        ).scalars().all()
        return len(list(rows))


async def _insert_version(
    db: Database,
    strategy_id: str,
    version: int,
    *,
    params: dict[str, object],
    code: str = CODE_V2,
) -> None:
    pk = await _strategy_pk(db, strategy_id)
    async with db.session() as session:
        session.add(
            models.StrategyVersion(
                strategy_pk=pk,
                version=version,
                params=params,
                code=code,
                code_hash=f"hash-{version}",
                params_schema={"fast": {"type": "int", "default": 10}},
                changelog="test",
                kind="CODE",
                plan=dict(_RUNTIME_PLAN),
                plan_schema_version=1,
                plan_hash="a" * 64,
            )
        )


async def _insert_backtest(
    db: Database,
    *,
    strategy_id: str,
    param_version: int,
    run_id: str = "run-1",
) -> None:
    async with db.session() as session:
        session.add(
            models.BacktestRun(
                run_id=run_id,
                owner_id=None,
                strategy_id=strategy_id,
                param_version=param_version,
                universe=[],
                interval_minutes=15,
                start_date=datetime(2026, 1, 1, tzinfo=UTC),
                end_date=datetime(2026, 2, 1, tzinfo=UTC),
            )
        )


async def _set_instance_status(
    db: Database, instance_id: str, status: str
) -> None:
    async with db.session() as session:
        instance = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one()
        instance.status = status


# ---------------------------------------------------------------- C10
async def test_list_scope_rules_and_instance_summary(services: Database) -> None:
    alice = await _seed_user(services, "alice")
    bob = await _seed_user(services, "bob")
    admin = await _seed_user(services, "admin", role="admin")
    a_strategy = await _create_strategy(alice)
    assert a_strategy["owner_id"] == int(alice.id)
    assert a_strategy["owner_username"] == "alice"
    await _create_strategy(bob)
    await _create_strategy(admin)

    alice_view = _user_view(alice)
    admin_view = _user_view(admin)

    mine = await strategies.list_all(alice_view)
    assert [row["strategy_id"] for row in mine["strategies"]] == [
        a_strategy["strategy_id"]
    ]
    assert mine["strategies"][0]["current_version"] == 1
    assert mine["strategies"][0]["updated_at"]
    assert mine["strategies"][0]["owner_id"] == int(alice.id)
    assert mine["strategies"][0]["owner_username"] == "alice"

    with pytest.raises(HTTPException) as exc:
        await strategies.list_all(alice_view, scope="all")
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "SCOPE_FORBIDDEN"

    # admin 默认 mine：只有自己的策略。
    admin_mine = await strategies.list_all(admin_view)
    assert [row["name"] for row in admin_mine["strategies"]] == ["stg-admin"]
    assert admin_mine["strategies"][0]["owner_username"] == "admin"

    all_rows = await strategies.list_all(admin_view, scope="all")
    assert len(all_rows["strategies"]) == 3
    alice_row = next(
        row
        for row in all_rows["strategies"]
        if row["strategy_id"] == a_strategy["strategy_id"]
    )
    assert alice_row["owner_id"] == int(alice.id)
    assert alice_row["owner_username"] == "alice"

    admin_detail = await strategies.detail(
        str(a_strategy["strategy_id"]), admin_view
    )
    assert admin_detail["owner_id"] == int(alice.id)
    assert admin_detail["owner_username"] == "alice"

    by_owner = await strategies.list_all(admin_view, owner_id=int(alice.id))
    assert [row["strategy_id"] for row in by_owner["strategies"]] == [
        a_strategy["strategy_id"]
    ]

    with pytest.raises(HTTPException) as exc:
        await strategies.list_all(admin_view, owner_id=99999)
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "OWNER_NOT_FOUND"

    instance = await strategy_service.create_instance(
        str(a_strategy["strategy_id"]),
        version=1,
        owner_id=int(alice.id),
        is_admin=False,
    )
    await _set_instance_status(services, instance["instance_id"], "RUNNING")
    summary = (await strategies.list_all(alice_view))["strategies"][0][
        "instance_summary"
    ]
    assert summary == {
        "total": 1,
        "running": 1,
        "mixed": False,
        "status": "running",
    }


# ---------------------------------------------------------------- C11
async def test_detail_exposes_effective_risk_and_editable(
    services: Database,
) -> None:
    user = await _seed_user(services, "detail-user")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])

    detail = await strategies.detail(strategy_id, _user_view(user))
    assert detail["owner_id"] == int(user.id)
    assert detail["owner_username"] == "detail-user"
    assert detail["risk_limits"] == {
        "max_symbol_margin_pct": "0.3",
        "max_total_margin_pct": "0.9",
    }
    assert detail["risk_source"] == "default"
    assert detail["risk_editable"] is True

    await strategy_service.add_version(
        strategy_id,
        **code_contract_kwargs(CODE_V2),
        params={"risk": {"max_symbol_margin_pct": "0.2", "max_total_margin_pct": None}},
        params_schema={},
        owner_id=int(user.id),
        is_admin=False,
        actor_name=user.username,
    )
    detail = await strategies.detail(strategy_id, _user_view(user))
    assert detail["current_version"] == 2
    assert detail["code"] == CODE_V2
    assert detail["risk_limits"] == {
        "max_symbol_margin_pct": "0.2",
        "max_total_margin_pct": None,
    }
    assert detail["risk_source"] == "version"

    await _mark_code(services, strategy_id, 2)
    instance = await strategy_service.create_instance(
        strategy_id,
        version=2,
        owner_id=int(user.id),
        is_admin=False,
    )
    await _set_instance_status(services, instance["instance_id"], "RUNNING")
    detail = await strategies.detail(strategy_id, _user_view(user))
    assert detail["risk_editable"] is False
    assert (await strategy_service.list_instances(owner_id=int(user.id)))[0][
        "risk_limits"
    ] is None


async def test_add_version_without_plan_is_422(services: Database) -> None:
    """无 PLAN 的新版本直接 422 PLAN_MISSING，不再隐式建 LEGACY。"""
    user = await _seed_user(services, "version-missing-plan")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    with pytest.raises(strategy_service.StrategyContractError) as excinfo:
        await strategy_service.add_version(
            strategy_id,
            source_code=CODE_V2,
            code={"entrypoints": {"demo": "Demo"}},
            owner_id=int(user.id),
            is_admin=False,
            actor_name=user.username,
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.code == "PLAN_MISSING"
    assert await _version_count(services, strategy_id) == 1


# ---------------------------------------------------------------- R-10 配置保存
async def test_invalid_risk_config_rejected_and_version_not_saved(
    services: Database,
) -> None:
    user = await _seed_user(services, "risk-invalid")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    payload = strategies.VersionCreate(
        **code_contract_kwargs(CODE_V2),
        params={"risk": {"max_symbol_margin_pct": "0"}},
    )
    with pytest.raises(HTTPException) as exc:
        await strategies.new_version(strategy_id, payload, _user_view(user))
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "RISK_CONFIG_INVALID"

    detail = await strategies.detail(strategy_id, _user_view(user))
    assert len(detail["versions"]) == 1
    assert detail["current_version"] == 1


async def test_risk_schema_reserved_and_audited(services: Database) -> None:
    user = await _seed_user(services, "risk-schema")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    result = await strategies.new_version(
        strategy_id,
        strategies.VersionCreate(
            **code_contract_kwargs(CODE_V2),
            params_schema={"risk": {"type": "int"}},
            params={},
        ),
        _user_view(user),
    )
    assert result["owner_id"] == int(user.id)
    assert result["owner_username"] == "risk-schema"
    assert result["params_schema"]["risk"] == strategy_service.RISK_PARAMS_SCHEMA[
        "risk"
    ]
    assert await _audit_count(services, "strategy.risk_schema_reserved") == 1


# ---------------------------------------------------------------- C12
async def test_switch_current_version_and_running_guard(
    services: Database,
) -> None:
    user = await _seed_user(services, "switch-user")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    await _insert_version(
        services,
        strategy_id,
        2,
        params={"risk": {"max_symbol_margin_pct": "0.25"}},
    )

    result = await strategies.switch_version(
        strategy_id,
        strategies.VersionSwitch(version=2),
        _user_view(user),
    )
    assert result["current_version"] == 2
    assert result["code"] == CODE_V2
    assert result["risk_source"] == "version"
    assert result["owner_id"] == int(user.id)
    assert result["owner_username"] == "switch-user"
    assert await _audit_count(services, "strategy.version.switch") == 1

    with pytest.raises(HTTPException) as exc:
        await strategies.switch_version(
            strategy_id,
            strategies.VersionSwitch(version=99),
            _user_view(user),
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "VERSION_NOT_FOUND"

    instance = await strategy_service.create_instance(
        strategy_id,
        version=2,
        owner_id=int(user.id),
        is_admin=False,
    )
    await _set_instance_status(services, instance["instance_id"], "RUNNING")
    await _insert_version(services, strategy_id, 3, params={})
    with pytest.raises(HTTPException) as exc:
        await strategies.switch_version(
            strategy_id,
            strategies.VersionSwitch(version=3),
            _user_view(user),
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "INSTANCE_RUNNING"


# ---------------------------------------------------------------- C13
async def test_delete_version_reference_protection(services: Database) -> None:
    user = await _seed_user(services, "del-version")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    await _insert_version(services, strategy_id, 2, params={})
    await _insert_version(services, strategy_id, 3, params={})
    await strategies.switch_version(
        strategy_id,
        strategies.VersionSwitch(version=3),
        _user_view(user),
    )

    # 实例引用版本 1
    instance = await strategy_service.create_instance(
        strategy_id,
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_version(strategy_id, 1, _user_view(user))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "VERSION_IN_USE"

    # 回测引用版本 2
    await _insert_backtest(services, strategy_id=strategy_id, param_version=2)
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_version(strategy_id, 2, _user_view(user))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "VERSION_IN_BACKTEST"

    # current_version 3
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_version(strategy_id, 3, _user_view(user))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "VERSION_IS_CURRENT"

    # 删除实例与回测引用后可删除该版本
    async with services.session() as session:
        row = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id
                    == instance["instance_id"]
                )
            )
        ).scalar_one()
        await session.delete(row)
        run = (
            await session.execute(
                select(models.BacktestRun).where(
                    models.BacktestRun.strategy_id == strategy_id
                )
            )
        ).scalar_one()
        await session.delete(run)
    await strategies.remove_version(strategy_id, 2, _user_view(user))
    detail = await strategies.detail(strategy_id, _user_view(user))
    assert [version["version"] for version in detail["versions"]] == [1, 3]

    # 最后一个版本
    other = await _create_strategy(user, params={})
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_version(
            str(other["strategy_id"]), 1, _user_view(user)
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "LAST_VERSION"


# ---------------------------------------------------------------- C14
async def test_delete_strategy_reference_protection(services: Database) -> None:
    user = await _seed_user(services, "del-strategy")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    strategy_pk = await _strategy_pk(services, strategy_id)
    instance = await strategy_service.create_instance(
        strategy_id,
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_strategy(strategy_id, _user_view(user))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "STRATEGY_HAS_INSTANCES"

    async with services.session() as session:
        row = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id
                    == instance["instance_id"]
                )
            )
        ).scalar_one()
        await session.delete(row)
    await _insert_backtest(services, strategy_id=strategy_id, param_version=1)
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_strategy(strategy_id, _user_view(user))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "STRATEGY_IN_BACKTEST"

    # R-22：只有 PENDING/RUNNING 阻塞；历史完成回测不阻塞删除，
    # 报告里的 strategy_name 快照仍保留。
    async with services.session() as session:
        run = (
            await session.execute(
                select(models.BacktestRun).where(
                    models.BacktestRun.strategy_id == strategy_id
                )
            )
        ).scalar_one()
        run.status = "SUCCEEDED"
        run.report = {"strategy_name": "stg-del-strategy", "summary": {}}
        await session.flush()
    assert await strategies.remove_strategy(strategy_id, _user_view(user)) == {
        "ok": True
    }
    async with services.session() as session:
        kept_run = (
            await session.execute(
                select(models.BacktestRun).where(
                    models.BacktestRun.strategy_id == strategy_id
                )
            )
        ).scalar_one()
        assert kept_run.report["strategy_name"] == "stg-del-strategy"
    async with services.session() as session:
        assert (
            await session.execute(
                select(models.Strategy).where(
                    models.Strategy.strategy_id == strategy_id
                )
            )
        ).first() is None
        assert (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy_pk
                )
            )
        ).first() is None

    # 越权/不存在统一 404
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_strategy(strategy_id, _user_view(user))
    assert exc.value.status_code == 404


# ---------------------------------------------------------------- F-53 实例删除
async def test_delete_instance_running_protection_and_logs_cleanup(
    services: Database,
) -> None:
    """F-53：运行中禁删；越权 404；删除实例同事务清理 strategy_logs。"""
    owner = await _seed_user(services, "del-instance")
    other = await _seed_user(services, "del-instance-other")
    strategy = await _create_strategy(owner)
    strategy_id = str(strategy["strategy_id"])
    instance = await strategy_service.create_instance(
        strategy_id,
        version=1,
        owner_id=int(owner.id),
        is_admin=False,
    )
    instance_id = str(instance["instance_id"])
    async with services.session() as session:
        session.add_all(
            [
                models.StrategyLog(
                    instance_id=instance_id, level="INFO", message="log-1"
                ),
                models.StrategyLog(
                    instance_id=instance_id, level="INFO", message="log-2"
                ),
            ]
        )

    # 越权统一 404，且不泄露实例存在性。
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_instance(instance_id, _user_view(other))
    assert exc.value.status_code == 404

    await _set_instance_status(services, instance_id, "RUNNING")
    with pytest.raises(HTTPException) as exc:
        await strategies.remove_instance(instance_id, _user_view(owner))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "INSTANCE_RUNNING"
    async with services.session() as session:
        assert (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one_or_none() is not None
        assert (
            await session.execute(
                select(func.count(models.StrategyLog.id)).where(
                    models.StrategyLog.instance_id == instance_id
                )
            )
        ).scalar_one() == 2

    await _set_instance_status(services, instance_id, "STOPPED")
    assert await strategies.remove_instance(instance_id, _user_view(owner)) == {
        "ok": True
    }
    async with services.session() as session:
        assert (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one_or_none() is None
        assert (
            await session.execute(
                select(func.count(models.StrategyLog.id)).where(
                    models.StrategyLog.instance_id == instance_id
                )
            )
        ).scalar_one() == 0
        audit = (
            await session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "strategy.instance.delete"
                )
            )
        ).scalar_one()
        assert audit.detail["instance_id"] == instance_id
        assert audit.detail["deleted_logs"] == 2

    with pytest.raises(HTTPException) as exc:
        await strategies.remove_instance(instance_id, _user_view(owner))
    assert exc.value.status_code == 404

    from futures_trading.processes.api_dashboard import app

    operation = app.openapi()["paths"]["/api/strategies/instances/{instance_id}"]
    assert "delete" in operation


# ---------------------------------------------------------------- C15
async def test_bulk_start_reports_207_on_partial_failure(
    services: Database,
) -> None:
    user = await _seed_user(services, "bulk-user")
    admin = await _seed_user(services, "bulk-admin", role="admin")
    await _seed_account(services, int(user.id), account_id=902)
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    strategy_pk = await _strategy_pk(services, strategy_id)

    with pytest.raises(HTTPException) as exc:
        await strategies.start_all(strategy_id, _user_view(admin))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "NO_INSTANCE"

    first = await strategy_service.create_instance(
        strategy_id,
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    await _insert_version(
        services,
        strategy_id,
        2,
        params={"risk": {"max_symbol_margin_pct": "0"}},
    )
    second = await strategy_service.create_instance(
        strategy_id,
        version=2,
        owner_id=int(user.id),
        is_admin=False,
    )

    response = await strategies.start_all(strategy_id, _user_view(admin))
    assert response.status_code == 207
    body = json.loads(response.body)
    assert body["ok"] is False
    assert len(body["results"]) == 1
    assert body["failed"][0]["instance_id"] == second["instance_id"]
    assert body["failed"][0]["code"] == "RISK_CONFIG_INVALID"
    assert (await _instance_row(services, first["instance_id"])).status == "STARTING"
    assert (await _instance_row(services, second["instance_id"])).status == "STOPPED"
    assert await _audit_count(services, "strategy.start_all") == 1

    stopped = await strategies.stop_all(strategy_id, _user_view(admin))
    assert stopped["results"]
    assert all(item["status"] == "STOPPED" for item in stopped["results"])
    assert await _audit_count(services, "strategy.stop_all") == 1

    # 全部失败 → 409
    await _set_instance_status(services, first["instance_id"], "STOPPED")
    async with services.session() as session:
        row = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy_pk,
                    models.StrategyVersion.version == 1,
                )
            )
        ).scalar_one()
        row.params = {"risk": {"max_symbol_margin_pct": "0"}}
    with pytest.raises(HTTPException) as exc:
        await strategies.start_all(strategy_id, _user_view(admin))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ALL_INSTANCES_FAILED"


# ---------------------------------------------------------------- 启动冻结
async def test_start_freezes_default_and_version_limits(
    services: Database,
) -> None:
    user = await _seed_user(services, "freeze-user")
    await _seed_account(services, int(user.id), account_id=903)
    strategy = await _create_strategy(
        user,
        params={"risk": {"max_symbol_margin_pct": "0.25", "max_total_margin_pct": None}},
    )
    strategy_id = str(strategy["strategy_id"])
    instance = await strategy_service.create_instance(
        strategy_id,
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    await strategy_service.start_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    row = await _instance_row(services, instance["instance_id"])
    assert row.risk_limits is not None
    assert row.risk_limits["max_symbol_margin_pct"] == "0.25"
    assert row.risk_limits["max_total_margin_pct"] is None
    assert row.risk_limits["source_version"] == 1
    assert row.risk_limits["defaults_applied"] is False

    # 重复 start（RUNNING/STARTING）幂等：不重写冻结值。
    async with services.session() as session:
        stored = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance["instance_id"]
                )
            )
        ).scalar_one()
        stored.risk_limits = {"max_symbol_margin_pct": "sentinel"}
    await strategy_service.start_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    assert (
        await _instance_row(services, instance["instance_id"])
    ).risk_limits == {"max_symbol_margin_pct": "sentinel"}

    # 停止后再次启动：按绑定版本重新冻结（同值）。
    await strategy_service.stop_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    await strategy_service.start_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    assert (
        await _instance_row(services, instance["instance_id"])
    ).risk_limits["max_symbol_margin_pct"] == "0.25"


async def test_old_version_without_risk_uses_defaults(services: Database) -> None:
    """R10-A16：旧版本无 params.risk → 启动冻结 30/90。"""
    user = await _seed_user(services, "default-user")
    await _seed_account(services, int(user.id), account_id=904)
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    instance = await strategy_service.create_instance(
        strategy_id,
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    await strategy_service.start_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    frozen = (await _instance_row(services, instance["instance_id"])).risk_limits
    assert frozen is not None
    assert frozen["max_symbol_margin_pct"] == "0.3"
    assert frozen["max_total_margin_pct"] == "0.9"
    assert frozen["defaults_applied"] is True
    assert mr.parse_frozen_limits(frozen).max_symbol_margin_pct == Decimal("0.30")


async def test_invalid_version_risk_blocks_start_and_keeps_stopped(
    services: Database,
) -> None:
    user = await _seed_user(services, "invalid-start")
    await _seed_account(services, int(user.id), account_id=905)
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    await _insert_version(
        services,
        strategy_id,
        2,
        params={"risk": {"max_symbol_margin_pct": "0"}},
    )
    instance = await strategy_service.create_instance(
        strategy_id,
        version=2,
        owner_id=int(user.id),
        is_admin=False,
    )
    with pytest.raises(strategy_service.StrategyContractError) as exc:
        await strategy_service.start_instance(
            instance["instance_id"],
            actor_id=int(user.id),
            actor_name=user.username,
            is_admin=True,
        )
    assert exc.value.code == "RISK_CONFIG_INVALID"
    row = await _instance_row(services, instance["instance_id"])
    assert row.status == "STOPPED"
    assert row.risk_limits is None
    assert await _audit_count(services, "strategy.start_rejected") == 1


# ---------------------------------------------------------------- 恢复冻结（升级边界）
async def _set_instance_snapshot(
    db: Database,
    instance_id: str,
    *,
    status: str | None = None,
    risk_limits: dict[str, object] | None = None,
    clear_risk_limits: bool = False,
) -> None:
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one()
        if status is not None:
            row.status = status
        if clear_risk_limits:
            row.risk_limits = None
        elif risk_limits is not None:
            row.risk_limits = risk_limits


async def test_recovery_running_with_null_freezes_defaults(
    services: Database,
) -> None:
    """升级前已 RUNNING 且 risk_limits=NULL：恢复时一次性冻结默认 30/90。"""
    user = await _seed_user(services, "recover-null")
    strategy = await _create_strategy(user)
    instance = await strategy_service.create_instance(
        str(strategy["strategy_id"]),
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    await _set_instance_snapshot(
        services,
        instance["instance_id"],
        status="RUNNING",
        clear_risk_limits=True,
    )
    await strategy_service.set_instance_status(instance["instance_id"], "RUNNING")
    frozen = (await _instance_row(services, instance["instance_id"])).risk_limits
    assert frozen is not None
    assert frozen["max_symbol_margin_pct"] == "0.3"
    assert frozen["max_total_margin_pct"] == "0.9"
    assert frozen["defaults_applied"] is True


async def test_recovery_running_keeps_existing_risk_limits(
    services: Database,
) -> None:
    """已有 risk_limits 的恢复不得重写（INV-R10-2）。"""
    user = await _seed_user(services, "recover-existing")
    strategy = await _create_strategy(user)
    instance = await strategy_service.create_instance(
        str(strategy["strategy_id"]),
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    sentinel = {
        "max_symbol_margin_pct": "0.11",
        "max_total_margin_pct": "0.22",
        "source_version": 1,
        "frozen_at": datetime.now().isoformat(),
    }
    await _set_instance_snapshot(
        services,
        instance["instance_id"],
        status="RUNNING",
        risk_limits=sentinel,
    )
    await strategy_service.set_instance_status(instance["instance_id"], "RUNNING")
    assert (
        await _instance_row(services, instance["instance_id"])
    ).risk_limits == sentinel


async def test_recovery_uses_bound_version_risk(services: Database) -> None:
    """恢复冻结读取绑定版本 params.risk（而非默认）。"""
    user = await _seed_user(services, "recover-version")
    strategy = await _create_strategy(
        user, params={"risk": {"max_symbol_margin_pct": "0.25"}}
    )
    instance = await strategy_service.create_instance(
        str(strategy["strategy_id"]),
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    await _set_instance_snapshot(
        services,
        instance["instance_id"],
        status="RUNNING",
        clear_risk_limits=True,
    )
    await strategy_service.set_instance_status(instance["instance_id"], "RUNNING")
    frozen = (await _instance_row(services, instance["instance_id"])).risk_limits
    assert frozen is not None
    assert frozen["max_symbol_margin_pct"] == "0.25"
    assert frozen["source_version"] == 1


async def test_repeated_start_on_active_with_null_freezes(services: Database) -> None:
    """ACTIVE 实例重复 start 只补 NULL 快照，不重写已有绑定/值。"""
    user = await _seed_user(services, "active-null")
    strategy = await _create_strategy(user)
    instance = await strategy_service.create_instance(
        str(strategy["strategy_id"]),
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    await _set_instance_snapshot(
        services,
        instance["instance_id"],
        status="RUNNING",
        clear_risk_limits=True,
    )
    await strategy_service.start_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    frozen = (await _instance_row(services, instance["instance_id"])).risk_limits
    assert frozen is not None
    assert frozen["max_symbol_margin_pct"] == "0.3"


# ---------------------------------------------------------------- R10-A12 全链
async def test_version_change_does_not_affect_running_or_restart(
    services: Database,
) -> None:
    user = await _seed_user(services, "a12-user")
    await _seed_account(services, int(user.id), account_id=906)
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    instance = await strategy_service.create_instance(
        strategy_id,
        version=1,
        owner_id=int(user.id),
        is_admin=False,
    )
    await strategy_service.start_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    assert (
        await _instance_row(services, instance["instance_id"])
    ).risk_limits["max_symbol_margin_pct"] == "0.3"

    # 新增更低版本 0.20：运行实例不受影响。
    await strategy_service.add_version(
        strategy_id,
        **code_contract_kwargs(CODE_V2),
        params={"risk": {"max_symbol_margin_pct": "0.2"}},
        owner_id=int(user.id),
        is_admin=False,
        actor_name=user.username,
    )
    assert (
        await _instance_row(services, instance["instance_id"])
    ).risk_limits["max_symbol_margin_pct"] == "0.3"

    # 新增更高版本 0.40：运行实例仍不受影响。
    await strategy_service.add_version(
        strategy_id,
        **code_contract_kwargs(CODE_V2),
        params={"risk": {"max_symbol_margin_pct": "0.4"}},
        owner_id=int(user.id),
        is_admin=False,
        actor_name=user.username,
    )
    assert (
        await _instance_row(services, instance["instance_id"])
    ).risk_limits["max_symbol_margin_pct"] == "0.3"

    # 停止/重启沿用实例绑定版本 1（0.30）。
    await strategy_service.stop_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    await strategy_service.start_instance(
        instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    assert (
        await _instance_row(services, instance["instance_id"])
    ).risk_limits["max_symbol_margin_pct"] == "0.3"

    # 新实例使用当前版本 3（0.40）。
    await _mark_code(services, strategy_id, 3)
    new_instance = await strategy_service.create_instance(
        strategy_id,
        version=3,
        owner_id=int(user.id),
        is_admin=False,
    )
    await strategy_service.start_instance(
        new_instance["instance_id"],
        actor_id=int(user.id),
        actor_name=user.username,
        is_admin=True,
    )
    assert (
        await _instance_row(services, new_instance["instance_id"])
    ).risk_limits["max_symbol_margin_pct"] == "0.4"


# ---------------------------------------------------------------- 资金切片有限性
@pytest.mark.parametrize("capital", ["NaN", "Infinity", "0", "-1"])
async def test_create_instance_rejects_non_finite_capital_slice(
    services: Database, capital: str
) -> None:
    user = await _seed_user(services, f"capital-{capital}")
    strategy = await _create_strategy(user)
    with pytest.raises(ValidationError, match="资金切片"):
        await strategy_service.create_instance(
            str(strategy["strategy_id"]),
            version=1,
            capital_slice=Decimal(capital),
            owner_id=int(user.id),
            is_admin=False,
        )


@pytest.mark.parametrize("capital", ["NaN", "Infinity"])
async def test_router_decimal_rejects_non_finite_capital_slice(
    capital: str,
) -> None:
    """路由 DTO 层即拒绝非有限 Decimal（Pydantic finite_number），不进服务层。"""
    with pytest.raises(PydanticValidationError, match="finite number"):
        strategies.InstanceCreate(
            version=1,
            capital_slice=Decimal(capital),
        )


# ---------------------------------------------------------------- C10/C11 归属字段
async def test_owner_fields_null_for_legacy_strategy(services: Database) -> None:
    """历史空 owner：列表/详情返回 null，不崩。"""
    admin = await _seed_user(services, "legacy-admin", role="admin")
    async with services.session() as session:
        session.add(
            models.Strategy(
                strategy_id="stg-legacy",
                name="legacy",
                owner_id=None,
                type="USER",
                universe=[],
                code=CODE_V1,
                params_schema={},
                current_version=None,
                status="READY",
            )
        )
    rows = await strategies.list_all(_user_view(admin), scope="all")
    legacy = next(
        row for row in rows["strategies"] if row["strategy_id"] == "stg-legacy"
    )
    assert legacy["owner_id"] is None
    assert legacy["owner_username"] is None

    detail = await strategies.detail("stg-legacy", _user_view(admin))
    assert detail["owner_id"] is None
    assert detail["owner_username"] is None


async def test_owner_username_null_when_lookup_misses(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """用户查不到（或已被清理）时 owner_id 保留、username 为 null，不崩。"""
    user = await _seed_user(services, "owner-miss")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])

    async def _no_usernames(_session: object, _ids: object) -> dict[int, str]:
        return {}

    async def _no_username(_session: object, _owner_id: object) -> None:
        return None

    monkeypatch.setattr(strategy_catalog, "_owner_usernames", _no_usernames)
    monkeypatch.setattr(strategy_catalog, "_owner_username", _no_username)

    rows = await strategies.list_all(_user_view(user))
    assert rows["strategies"][0]["owner_id"] == int(user.id)
    assert rows["strategies"][0]["owner_username"] is None

    detail = await strategies.detail(strategy_id, _user_view(user))
    assert detail["owner_id"] == int(user.id)
    assert detail["owner_username"] is None


# ---------------------------------------------------------------- 私有访问


_PRIVATE_ACCESS_CODE = """
from futures_trading.strategy_sdk import Strategy

class Demo(Strategy):
    def on_bar(self, ctx, bar):
        ctx._runtime
"""


async def _owner_strategy_count(db: Database, owner_id: int) -> int:
    async with db.session() as session:
        return int(
            (
                await session.execute(
                    select(func.count(models.Strategy.id)).where(
                        models.Strategy.owner_id == owner_id
                    )
                )
            ).scalar_one()
        )


async def _version_count(db: Database, strategy_id: str) -> int:
    pk = await _strategy_pk(db, strategy_id)
    async with db.session() as session:
        return int(
            (
                await session.execute(
                    select(func.count(models.StrategyVersion.id)).where(
                        models.StrategyVersion.strategy_pk == pk
                    )
                )
            ).scalar_one()
        )


async def test_create_strategy_private_access_422_and_not_saved(
    services: Database,
) -> None:
    """DB：create_strategy 命中 SDK_PRIVATE_ACCESS 时 422，且策略不落库。"""
    user = await _seed_user(services, "private-create")
    with pytest.raises(strategy_service.StrategyContractError) as excinfo:
        await strategy_service.create_strategy(
            name="private-create",
            mode="CODE",
            plan=dict(_RUNTIME_PLAN),
            source_code=_PRIVATE_ACCESS_CODE,
            entrypoints={"demo": "Demo"},
            owner_id=int(user.id),
            is_admin=False,
            actor_name=user.username,
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.code == "SDK_PRIVATE_ACCESS"
    assert excinfo.value.context["path"] == "/source_code"
    assert await _owner_strategy_count(services, int(user.id)) == 0


async def test_create_strategy_api_private_access_422(services: Database) -> None:
    """API：POST /api/strategies 私有访问 → 422 SDK_PRIVATE_ACCESS，且不落库。"""
    user = await _seed_user(services, "private-create-api")
    payload = strategies.StrategyCreate(
        name="private-create-api",
        mode="CODE",
        plan=dict(_RUNTIME_PLAN),
        source_code=_PRIVATE_ACCESS_CODE,
        code={"entrypoints": {"demo": "Demo"}},
    )
    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(payload, _user_view(user))
    assert excinfo.value.status_code == 422
    detail = excinfo.value.detail
    assert detail["code"] == "SDK_PRIVATE_ACCESS"
    assert detail["path"] == "/source_code"
    assert await _owner_strategy_count(services, int(user.id)) == 0


async def test_add_version_private_access_422_and_not_saved(
    services: Database,
) -> None:
    """DB：add_version 命中 SDK_PRIVATE_ACCESS 时 422，且版本数不变。"""
    user = await _seed_user(services, "private-version")
    created = await _create_strategy(user)
    strategy_id = str(created["strategy_id"])
    with pytest.raises(strategy_service.StrategyContractError) as excinfo:
        await strategy_service.add_version(
            strategy_id,
            mode="CODE",
            plan=dict(_RUNTIME_PLAN),
            source_code=_PRIVATE_ACCESS_CODE,
            entrypoints={"demo": "Demo"},
            owner_id=int(user.id),
            is_admin=False,
            actor_name=user.username,
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.code == "SDK_PRIVATE_ACCESS"
    assert excinfo.value.context["path"] == "/source_code"
    assert await _version_count(services, strategy_id) == 1


async def test_add_version_api_private_access_422(services: Database) -> None:
    """API：POST /api/strategies/{id}/versions 私有访问 → 422，且版本数不变。"""
    user = await _seed_user(services, "private-version-api")
    created = await _create_strategy(user)
    strategy_id = str(created["strategy_id"])
    payload = strategies.VersionCreate(
        mode="CODE",
        plan=dict(_RUNTIME_PLAN),
        source_code=_PRIVATE_ACCESS_CODE,
        code={"entrypoints": {"demo": "Demo"}},
    )
    with pytest.raises(HTTPException) as excinfo:
        await strategies.new_version(strategy_id, payload, _user_view(user))
    assert excinfo.value.status_code == 422
    detail = excinfo.value.detail
    assert detail["code"] == "SDK_PRIVATE_ACCESS"
    assert detail["path"] == "/source_code"
    assert await _version_count(services, strategy_id) == 1


@pytest.mark.parametrize("status", ["SUCCEEDED", "COMPLETED", "FAILED", "CANCELLED"])
async def test_delete_strategy_ignores_finished_backtests(
    services: Database, status: str
) -> None:
    """R-22：仅 PENDING/RUNNING 阻塞；历史终态回测保留且不阻塞删除。"""
    user = await _seed_user(services, f"del-finished-{status.lower()}")
    strategy = await _create_strategy(user)
    strategy_id = str(strategy["strategy_id"])
    await _insert_backtest(services, strategy_id=strategy_id, param_version=1)
    async with services.session() as session:
        run = (
            await session.execute(
                select(models.BacktestRun).where(
                    models.BacktestRun.strategy_id == strategy_id
                )
            )
        ).scalar_one()
        run.status = status
        run.report = {"strategy_name": "finished-snapshot"}
        await session.flush()
    assert await strategies.remove_strategy(strategy_id, _user_view(user)) == {
        "ok": True
    }
    async with services.session() as session:
        kept = (
            await session.execute(
                select(models.BacktestRun).where(
                    models.BacktestRun.strategy_id == strategy_id
                )
            )
        ).scalar_one()
        assert kept.status == status
        assert kept.report["strategy_name"] == "finished-snapshot"
