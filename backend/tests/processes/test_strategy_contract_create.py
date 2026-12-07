"""B8-D：策略创建/版本 PLAN+IR/CODE 契约（路由级）。

覆盖：
- IR / CODE / 模板创建与新版；自动 plan_hash/compiled_hash/code_hash 与 kind；
- 详情/版本返回规则链；
- PLAN 缺失、IR+code 混用、校验失败、legacy 拒绝、权限 404；
- F-102 幂等（创建与追加版本）。
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from futures_trading.common.security import hash_password
from futures_trading.trading.application import (
    default_strategies,
    quota_service,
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
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.domain.strategy_plan.validator import validate_plan
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import strategies

pytestmark = pytest.mark.asyncio

CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Demo(Strategy):
    name = "demo"
    supported_intervals = ("15m",)
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass
"""


def _plan(
    *,
    source: str = "form_generated",
    rule_id: str = "trend_pullback",
    evaluation: list[str] | None = None,
    summary: str = "多周期趋势回踩",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": source,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {
            "execution": "1m",
            "evaluation": evaluation or ["3m", "15m", "60m"],
        },
        "rules": [
            {
                "id": rule_id,
                "name": "趋势回踩",
                "summary": summary,
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _cmp(left: dict[str, Any], op: str, right: dict[str, Any]) -> dict[str, Any]:
    return {"op": "CMP", "left": left, "cmp": op, "right": right}


def _bar(field: str, tf: str) -> dict[str, Any]:
    return {"kind": "BAR_FIELD", "field": field, "tf": tf}


def _ema(period: int, tf: str) -> dict[str, Any]:
    return {"kind": "INDICATOR", "name": "ema", "params": {"period": period}, "tf": tf}


def _ir(*, summary_meta: str = "多周期趋势回踩") -> dict[str, Any]:
    """前端向导多阶段/多周期结构（AND + 状态机 + ATR 止损）。"""
    trend_ready = _cmp(_ema(20, "60m"), "GT", _ema(60, "60m"))
    pullback = _cmp(_bar("close", "3m"), "GT", _ema(20, "15m"))
    return {
        "schema_version": 1,
        "meta": {"name": summary_meta},
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["3m", "15m", "60m"]},
        "rules": [
            {
                "id": "trend_pullback",
                "enabled": True,
                "symbols": None,
                "timeframes": ["3m", "15m", "60m"],
                "evaluate_on": ["3m"],
                "conditions": {"op": "AND", "args": [trend_ready, pullback]},
                "state_machine": {
                    "initial": "FLAT",
                    "states": {
                        "FLAT": {"on": [{"to": "ARMED", "when": pullback}]},
                        "ARMED": {
                            "on": [
                                {
                                    "to": "IN_POSITION",
                                    "when": _cmp(
                                        _bar("close", "3m"),
                                        "CROSS_OVER",
                                        _ema(20, "15m"),
                                    ),
                                    "actions": [
                                        {
                                            "type": "OPEN",
                                            "direction": "LONG",
                                            "lots": "risk",
                                            "stop": {
                                                "kind": "ATR",
                                                "mult": 2,
                                                "tf": "15m",
                                            },
                                        }
                                    ],
                                }
                            ]
                        },
                        "IN_POSITION": {
                            "on": [
                                {
                                    "to": "FLAT",
                                    "when": _cmp(
                                        {
                                            "kind": "POSITION",
                                            "field": "quantity",
                                            "symbol": "self",
                                        },
                                        "LTE",
                                        {"kind": "CONST", "value": "0"},
                                    ),
                                }
                            ]
                        },
                    },
                },
                "actions": [{"type": "CLOSE", "scope": "rule"}],
                "execution": {"mode": "next_open", "max_slippage_ticks": 2},
                "cooldown": {"after_open_bars": 1, "after_close_bars": 1, "scope": "entry"},
                "params": {},
            }
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


def _code_plan() -> dict[str, Any]:
    plan = _plan(source="custom_code", rule_id="demo", evaluation=["15m"])
    return plan


def _code_ir() -> dict[str, Any]:
    """CODE 只需要 PLAN；入口由 code.entrypoints 提供。"""
    return {}


@pytest.fixture
async def contract_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    monkeypatch.setattr(quota_service, "database", db)
    return db


async def _seed_user(
    db: Database, username: str, *, role: str = "admin"
) -> SimpleNamespace:
    async with db.session() as session:
        user = models.WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role=role,
        )
        session.add(user)
        await session.flush()
        return SimpleNamespace(id=int(user.id), role=user.role, username=user.username)


def _detail(exc: HTTPException) -> dict[str, Any]:
    assert isinstance(exc.detail, dict)
    return exc.detail


async def _strategy_count(db: Database, *, name: str | None = None) -> int:
    stmt = select(func.count()).select_from(models.Strategy)
    if name is not None:
        stmt = stmt.where(models.Strategy.name == name)
    async with db.session() as session:
        return int((await session.execute(stmt)).scalar_one())


async def _version_count(db: Database, strategy_id: str) -> int:
    async with db.session() as session:
        strategy = (
            await session.execute(
                select(models.Strategy).where(
                    models.Strategy.strategy_id == strategy_id
                )
            )
        ).scalar_one()
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(models.StrategyVersion)
                    .where(models.StrategyVersion.strategy_pk == strategy.id)
                )
            ).scalar_one()
        )


async def _versions(db: Database, strategy_id: str) -> list[models.StrategyVersion]:
    async with db.session() as session:
        strategy = (
            await session.execute(
                select(models.Strategy).where(
                    models.Strategy.strategy_id == strategy_id
                )
            )
        ).scalar_one()
        return list(
            (
                await session.execute(
                    select(models.StrategyVersion)
                    .where(models.StrategyVersion.strategy_pk == strategy.id)
                    .order_by(models.StrategyVersion.version)
                )
            )
            .scalars()
            .all()
        )


async def test_create_ir_writes_plan_ir_hashes_and_kind(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "ir-admin")
    result = await strategies.create(
        strategies.StrategyCreate(
            name="多周期趋势",
            mode="ir",
            plan=_plan(),
            ir=_ir(),
            universe=["rb"],
        ),
        admin,
    )
    assert result["kind"] == "IR"
    assert result["runnable"] is True
    assert result["plan"]["rules"][0]["id"] == "trend_pullback"
    assert result["plan_source"] == "form_generated"
    assert result["plan_hash"]
    assert result["compiled_hash"]
    assert result["ir_schema_version"] == 1
    assert result["rules"][0]["id"] == "trend_pullback"
    assert result["rule_chain"]
    version = result["versions"][0]
    assert version["kind"] == "IR"
    assert version["plan_hash"] == result["plan_hash"]
    assert version["compiled_hash"] == result["compiled_hash"]
    assert version["rules"][0]["evaluate_on"] == ["3m"]

    rows = await _versions(contract_db, str(result["strategy_id"]))
    assert len(rows) == 1
    stored = rows[0]
    assert stored.kind == "IR"
    assert stored.plan_hash == result["plan_hash"]
    assert stored.compiled_hash == result["compiled_hash"]
    assert stored.plan is not None
    assert stored.ir is not None
    assert stored.ir_schema_version == 1
    assert stored.plan_schema_version == 1
    assert stored.code is None


async def test_create_ir_merges_request_params_into_ir(contract_db: Database) -> None:
    """INV-IR-09：请求 params 合并进 ir.params（唯一参数源），版本/回测同源。"""
    admin = await _seed_user(contract_db, "ir-param-admin")
    plan = _plan()
    ir = _ir()
    ir["params_schema"] = {
        "fast": {"label": "快线周期", "type": "int", "default": 20, "min": 2}
    }
    result = await strategies.create(
        strategies.StrategyCreate(
            name="IR 参数合并",
            mode="ir",
            plan=plan,
            ir=ir,
            params_schema=ir["params_schema"],
            params={"fast": 30},
            universe=["rb"],
        ),
        admin,
    )
    stored = (await _versions(contract_db, str(result["strategy_id"])))[0]
    assert stored.ir is not None
    assert stored.ir["params"] == {"fast": 30}
    assert stored.params["fast"] == 30
    # 保存后的 ir 重新校验必须得到相同 compiled_hash（回测快照校验同源）。
    normalized = validate_ir(stored.ir, plan=validate_plan(plan, mode="ir").normalized_plan)
    assert normalized.normalized_ir["params"] == {"fast": 30}
    assert normalized.compiled_hash == stored.compiled_hash


async def test_create_code_writes_plan_code_and_entrypoints(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "code-admin")
    result = await strategies.create(
        strategies.StrategyCreate(
            name="自定义趋势",
            mode="custom_code",
            plan=_code_plan(),
            source_code=CODE,
            code={"entrypoints": {"demo": "Demo"}},
            universe=["rb"],
        ),
        admin,
    )
    assert result["kind"] == "CODE"
    assert result["runnable"] is True
    assert result["plan_source"] == "custom_code"
    assert result["plan_hash"]
    assert result["compiled_hash"] is None
    assert result["ir"] is None
    assert result["code"] == CODE
    assert result["rules"][0]["id"] == "demo"

    stored = (await _versions(contract_db, str(result["strategy_id"])))[0]
    assert stored.kind == "CODE"
    assert stored.code == CODE
    assert stored.code_hash
    assert stored.plan is not None
    assert stored.ir is None
    assert stored.compiled_hash is None


async def test_create_code_persists_entrypoints_and_version_reuses_them(
    contract_db: Database,
) -> None:
    """CODE 入口映射持久化到版本列；新版未显式提交时复用，禁止按类顺序猜。"""
    admin = await _seed_user(contract_db, "code-entry-admin")
    created = await strategies.create(
        strategies.StrategyCreate(
            name="CODE 入口持久化",
            mode="CODE",
            plan=_code_plan(),
            source_code=CODE,
            code={"entrypoints": {"demo": "Demo"}},
        ),
        admin,
    )
    assert created["code_entrypoints"] == {"demo": "Demo"}
    assert created["versions"][0]["code_entrypoints"] == {"demo": "Demo"}
    stored = (await _versions(contract_db, str(created["strategy_id"])))[0]
    assert stored.code_entrypoints == {"demo": "Demo"}

    # 新版不传 entrypoints：复用上一版映射。
    updated = await strategies.new_version(
        str(created["strategy_id"]),
        strategies.VersionCreate(
            mode="CODE",
            plan=_code_plan(),
            source_code=CODE,
            changelog="复用入口",
        ),
        admin,
    )
    assert updated["versions"][1]["code_entrypoints"] == {"demo": "Demo"}
    stored_versions = await _versions(contract_db, str(created["strategy_id"]))
    assert stored_versions[1].code_entrypoints == {"demo": "Demo"}

    # 不存在的入口类名必须 422，不允许后端/前端按声明顺序猜。
    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(
                name="CODE 错误入口",
                mode="CODE",
                plan=_code_plan(),
                source_code=CODE,
                code={"entrypoints": {"demo": "NotDefined"}},
            ),
            admin,
        )
    assert _detail(excinfo.value)["code"] == "CODE_INVALID"

    # 只给 rule_id 列表（无类名映射）也必须 422。
    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(
                name="CODE 列表入口",
                mode="CODE",
                plan=_code_plan(),
                source_code=CODE,
                code={"entrypoints": ["demo"]},
            ),
            admin,
        )
    assert _detail(excinfo.value)["code"] == "CODE_INVALID"


async def test_create_ir_is_idempotent(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "idem-admin")
    payload = strategies.StrategyCreate(
        name="幂等 IR",
        mode="ir",
        plan=_plan(),
        ir=_ir(),
        universe=["rb"],
    )
    first = await strategies.create(payload, admin)
    second = await strategies.create(
        strategies.StrategyCreate(
            name="幂等 IR",
            mode="ir",
            plan=_plan(),
            ir=_ir(),
            universe=["rb"],
        ),
        admin,
    )
    assert second["strategy_id"] == first["strategy_id"]
    assert await _strategy_count(contract_db, name="幂等 IR") == 1
    assert await _version_count(contract_db, str(first["strategy_id"])) == 1


async def test_add_ir_version_keeps_history_and_rule_chain(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "ver-admin")
    created = await strategies.create(
        strategies.StrategyCreate(
            name="IR 版本",
            mode="ir",
            plan=_plan(),
            ir=_ir(),
            universe=["rb"],
        ),
        admin,
    )
    strategy_id = str(created["strategy_id"])
    updated = await strategies.new_version(
        strategy_id,
        strategies.VersionCreate(
            mode="ir",
            plan=_plan(summary="第二版：补充过滤"),
            ir=_ir(summary_meta="第二版"),
            changelog="第二版",
        ),
        admin,
    )
    assert updated["current_version"] == 2
    assert updated["kind"] == "IR"
    assert len(updated["versions"]) == 2
    assert updated["versions"][1]["kind"] == "IR"
    assert updated["versions"][1]["changelog"] == "第二版"
    assert updated["rule_chain"]
    assert updated["versions"][1]["rule_chain"]
    assert await _version_count(contract_db, strategy_id) == 2


async def test_add_ir_version_is_idempotent(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "ver-idem-admin")
    created = await strategies.create(
        strategies.StrategyCreate(
            name="版本幂等",
            mode="ir",
            plan=_plan(),
            ir=_ir(),
            universe=["rb"],
        ),
        admin,
    )
    strategy_id = str(created["strategy_id"])
    payload = strategies.VersionCreate(
        mode="ir",
        plan=_plan(summary="第二版"),
        ir=_ir(summary_meta="第二版"),
        changelog="第二版",
    )
    first = await strategies.new_version(strategy_id, payload, admin)
    second = await strategies.new_version(strategy_id, payload, admin)
    assert first["current_version"] == 2
    assert second["current_version"] == 2
    assert await _version_count(contract_db, strategy_id) == 2


async def test_template_creation_generates_plan(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "template-admin")
    result = await strategies.create(
        strategies.StrategyCreate(
            name="模板策略",
            template_key=default_strategies.DEFAULT_TEMPLATE_KEY,
            universe=["rb"],
            params={"fast_window": 8},
        ),
        admin,
    )
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    assert template is not None
    assert result["kind"] == "CODE"
    assert result["runnable"] is True
    assert result["plan_source"] == "form_generated"
    assert result["plan_hash"]
    assert result["rules"][0]["id"] == "default_trend_atr"
    assert result["code"] == template.code
    assert result["versions"][0]["kind"] == "CODE"
    assert result["versions"][0]["params"]["fast_window"] == 8
    stored = (await _versions(contract_db, str(result["strategy_id"])))[0]
    assert stored.plan is not None
    assert stored.plan["rules"][0]["id"] == "default_trend_atr"
    assert stored.ir is None


async def test_plan_missing_is_rejected_before_persist(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "missing-admin")
    for mode, kwargs in (
        ("ir", {"ir": _ir()}),
        ("custom_code", {"source_code": CODE, "code": {"entrypoints": {"demo": "Demo"}}}),
    ):
        with pytest.raises(HTTPException) as excinfo:
            await strategies.create(
                strategies.StrategyCreate(name="缺 PLAN", mode=mode, **kwargs),
                admin,
            )
        assert excinfo.value.status_code == 422
        assert _detail(excinfo.value)["code"] == "PLAN_MISSING"
    assert await _strategy_count(contract_db, name="缺 PLAN") == 0


async def test_ir_and_code_payloads_are_mutually_exclusive(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "mix-admin")
    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(
                name="IR 带代码",
                mode="ir",
                plan=_plan(),
                ir=_ir(),
                source_code=CODE,
            ),
            admin,
        )
    assert _detail(excinfo.value)["code"] == "IR_INVALID"
    assert _detail(excinfo.value)["path"] == "/source_code"

    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(
                name="CODE 带 IR",
                mode="CODE",
                plan=_code_plan(),
                source_code=CODE,
                code={"entrypoints": {"demo": "Demo"}},
                ir=_code_ir(),
            ),
            admin,
        )
    assert _detail(excinfo.value)["code"] == "CODE_INVALID"
    assert await _strategy_count(contract_db) == 0


async def test_invalid_plan_and_ir_are_not_persisted(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "invalid-admin")
    bad_ir = copy.deepcopy(_ir())
    bad_ir["schema_version"] = 2
    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(
                name="非法 IR", mode="ir", plan=_plan(), ir=bad_ir
            ),
            admin,
        )
    detail = _detail(excinfo.value)
    assert detail["code"] == "IR_SCHEMA_VERSION_UNSUPPORTED"
    assert detail["path"] == "/schema_version"

    bad_plan = _plan()
    bad_plan["rules"] = []
    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(
                name="非法 PLAN", mode="ir", plan=bad_plan, ir=_ir()
            ),
            admin,
        )
    assert _detail(excinfo.value)["code"] == "PLAN_INVALID"
    assert await _strategy_count(contract_db) == 0


async def test_code_entrypoint_mismatch_and_missing_source_are_rejected(
    contract_db: Database,
) -> None:
    admin = await _seed_user(contract_db, "code-invalid-admin")
    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(
                name="入口不匹配",
                mode="custom_code",
                plan=_code_plan(),
                source_code=CODE,
                code={"entrypoints": {"other": "Demo"}},
            ),
            admin,
        )
    assert _detail(excinfo.value)["code"] == "PLAN_RULE_MISMATCH"

    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(
                name="缺源码",
                mode="CODE",
                plan=_code_plan(),
                code={"entrypoints": {"demo": "Demo"}},
            ),
            admin,
        )
    assert _detail(excinfo.value)["code"] == "CODE_INVALID"
    assert await _strategy_count(contract_db) == 0


async def test_legacy_mode_is_rejected(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "legacy-admin")
    with pytest.raises(HTTPException) as excinfo:
        await strategies.create(
            strategies.StrategyCreate(name="历史", mode="legacy", code=CODE),
            admin,
        )
    assert excinfo.value.status_code == 422
    assert _detail(excinfo.value)["code"] == "LEGACY_STRATEGY_RETIRED"
    assert await _strategy_count(contract_db) == 0


async def test_version_permission_denied_is_404(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "owner-admin")
    other = await _seed_user(contract_db, "other-user", role="user")
    created = await strategies.create(
        strategies.StrategyCreate(
            name="私有 IR",
            mode="ir",
            plan=_plan(),
            ir=_ir(),
            universe=["rb"],
        ),
        admin,
    )
    with pytest.raises(HTTPException) as excinfo:
        await strategies.new_version(
            str(created["strategy_id"]),
            strategies.VersionCreate(
                mode="ir",
                plan=_plan(summary="越权版"),
                ir=_ir(summary_meta="越权版"),
                changelog="越权",
            ),
            other,
        )
    assert excinfo.value.status_code == 404
    assert _detail(excinfo.value)["code"] == "STRATEGY_NOT_FOUND"


async def test_detail_exposes_rule_chain_for_versions(contract_db: Database) -> None:
    admin = await _seed_user(contract_db, "detail-admin")
    created = await strategies.create(
        strategies.StrategyCreate(
            name="详情契约",
            mode="ir",
            plan=_plan(),
            ir=_ir(),
            universe=["rb"],
        ),
        admin,
    )
    detail = await strategies.detail(str(created["strategy_id"]), admin)
    assert detail["kind"] == "IR"
    assert detail["rules"][0]["id"] == "trend_pullback"
    assert detail["rule_chain"]
    version = detail["versions"][0]
    assert version["rules"][0]["chain"]
    assert version["rule_chain"] == detail["rule_chain"]
