"""strategy_dry_run_gate：传输错误映射 + 保存/启动失败无副作用。

测试接缝：``conftest`` 默认把 gate client 换成 PASS fake；本文件对失败路径
显式注入 fake client，验证 413/429/503/504/422 映射，以及 create/add_version/
start 在 gate 失败时不落库、不进 STARTING、不冻结 risk_limits。
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from futures_trading.common.security import hash_password
from futures_trading.trading.application import (
    quota_service,
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_intent_service,
    strategy_runtime_observation,
    strategy_service,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.application import (
    strategy_dry_run_gate as gate,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.validation_client import (
    ValidationBusy,
    ValidationTimeout,
    ValidationUnavailable,
)

CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Demo(Strategy):
    name = "demo"
    supported_intervals = ("15m",)
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass
"""

PLAN = {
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


class _Client:
    def __init__(self, *, result=None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.requests = []

    async def submit(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.result


def _pass_client() -> _Client:
    return _Client(
        result={
            "ok": True,
            "verdict": "PASS",
            "layers": {},
            "actions": [],
            "logs": [],
            "errors": [],
            "duration_ms": 1,
            "sample": None,
        }
    )


async def _execute(client, **overrides):
    base = dict(
        mode="CODE",
        plan=dict(PLAN),
        source_code=CODE,
        code={"entrypoints": {"demo": "Demo"}},
        params_schema={},
        params={},
    )
    base.update(overrides)
    return await gate.execute_dry_run(gate.input_from_draft(**base), client=client)


async def test_pass_result_is_returned() -> None:
    client = _pass_client()
    result = await _execute(client)
    assert result["ok"] is True
    assert len(client.requests) == 1
    assert client.requests[0].kind == "CODE"


@pytest.mark.parametrize(
    "result",
    [
        {"ok": "false", "verdict": "FAIL"},
        {"ok": "true", "verdict": "PASS"},
        {"ok": 1, "verdict": "PASS"},
        {"ok": None, "verdict": "PASS"},
        {"ok": False, "verdict": "PASS"},
        {"ok": True, "verdict": "FAIL"},
        {"ok": True, "verdict": "pass"},
        {"ok": True},
    ],
)
async def test_non_strict_pass_is_fail_closed(result: dict[str, object]) -> None:
    """ok 必须是布尔 True 且 verdict 精确 PASS；其余一律失败。"""
    with pytest.raises(gate.StrategyDryRunError) as excinfo:
        await _execute(_Client(result=result))
    assert excinfo.value.status_code == 422
    assert excinfo.value.code == "STRATEGY_DRY_RUN_FAILED"


async def test_failed_result_maps_422_with_layers_actions_logs() -> None:
    client = _Client(
        result={
            "ok": False,
            "verdict": "FAIL",
            "code": "STRATEGY_DRY_RUN_FAILED",
            "message": "策略运行检查未通过",
            "layers": {"static": {"ok": True, "duration_ms": 1},
                       "simulation": {"ok": False, "duration_ms": 2}},
            "actions": [{"symbol": "rb"}],
            "logs": [{"level": "INFO", "message": "x"}],
            "errors": [{"layer": "simulation", "code": "STATE_INVALID", "message": "boom"}],
            "duration_ms": 3,
            "sample": {"simulated": True},
        }
    )
    with pytest.raises(gate.StrategyDryRunError) as excinfo:
        await _execute(client)
    exc = excinfo.value
    assert exc.status_code == 422
    assert exc.code == "STRATEGY_DRY_RUN_FAILED"
    assert exc.context["layer"] == "simulation"
    assert exc.context["actions"] == [{"symbol": "rb"}]
    assert exc.context["errors"][0]["code"] == "STATE_INVALID"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (ValidationUnavailable("worker down"), 503, "STRATEGY_DRY_RUN_UNAVAILABLE"),
        (ValidationTimeout("slow"), 504, "STRATEGY_DRY_RUN_TIMEOUT"),
        (ValidationBusy("full"), 429, "STRATEGY_DRY_RUN_BUSY"),
    ],
)
async def test_transport_errors_map_fail_closed(
    error: Exception, status: int, code: str
) -> None:
    with pytest.raises(gate.StrategyDryRunError) as excinfo:
        await _execute(_Client(error=error))
    assert excinfo.value.status_code == status
    assert excinfo.value.code == code


async def test_oversize_source_is_rejected_before_dispatch() -> None:
    client = _pass_client()
    with pytest.raises(gate.StrategyDryRunError) as excinfo:
        await _execute(client, source_code="x" * (256 * 1024 + 1))
    assert excinfo.value.status_code == 413
    assert excinfo.value.code == "STRATEGY_DRY_RUN_TOO_LARGE"
    assert client.requests == []


def test_input_from_instance_prefers_frozen_snapshots() -> None:
    instance = SimpleNamespace(
        instance_id="inst-1",
        runtime_kind="IR",
        plan_snapshot={"frozen": True},
        ir_snapshot={"frozen_ir": True},
        plan_hash="p" * 64,
        compiled_hash="c" * 64,
        runtime_config={"execution_timeframe": "1m"},
        capital_slice=Decimal("500000"),
    )
    version = SimpleNamespace(
        plan={"version": True},
        ir={"version_ir": True},
        params_schema={},
        params={},
        plan_hash="v" * 64,
        compiled_hash="v" * 64,
        code=None,
        code_entrypoints=None,
        code_hash=None,
    )
    payload = gate.input_from_instance(instance, version, account_id=9)
    assert payload.kind == "IR"
    assert payload.plan == {"frozen": True}
    assert payload.ir == {"frozen_ir": True}
    assert payload.expected_plan_hash == "p" * 64
    assert payload.expected_compiled_hash == "c" * 64
    assert payload.initial_capital == Decimal("500000")
    assert payload.account_id == 9


# ---------------------------------------------------------------- IR 参数合并


def test_input_from_draft_merges_ir_params_and_excludes_risk() -> None:
    """草稿 IR 顶层 params（除 risk）必须进入 ir.params，与保存口径一致。"""
    payload = gate.input_from_draft(
        mode="ir",
        ir={"schema_version": 1, "params": {"fast": 5, "slow": 20}},
        params={"fast": 8, "threshold": 1.5, "risk": {"max_position_pct": 0.3}},
    )
    assert payload.kind == "IR"
    assert payload.ir["params"] == {"fast": 8, "slow": 20, "threshold": 1.5}
    assert "risk" not in payload.ir["params"]
    # risk 只保留在顶层 params（版本级 R-10 保留键）。
    assert payload.params == {
        "fast": 8,
        "threshold": 1.5,
        "risk": {"max_position_pct": 0.3},
    }


async def test_draft_ir_param_change_reaches_worker_request() -> None:
    """修改 IR 顶层参数会改变下发给 worker 的 ir.params（否则结果不会变）。"""
    clients = []
    for fast in (8, 21):
        client = _pass_client()
        clients.append(client)
        await gate.execute_dry_run(
            gate.input_from_draft(
                mode="IR",
                ir={"schema_version": 1, "params": {"fast": 5}},
                params={"fast": fast, "risk": {"max_position_pct": 0.3}},
            ),
            client=client,
        )
    fast_request = clients[0].requests[0]
    slow_request = clients[1].requests[0]
    assert fast_request.ir["params"] == {"fast": 8}
    assert slow_request.ir["params"] == {"fast": 21}
    assert fast_request.ir["params"] != slow_request.ir["params"]
    assert "risk" not in fast_request.ir["params"]
    assert fast_request.params["risk"] == {"max_position_pct": 0.3}


def test_input_from_version_snapshot_merges_ir_params() -> None:
    payload = gate.input_from_version_snapshot(
        {
            "kind": "IR",
            "plan": {"schema_version": 1},
            "ir": {"schema_version": 1, "params": {"fast": 5}},
            "params": {"fast": 13, "risk": {"max_position_pct": 0.2}},
        }
    )
    assert payload.ir["params"] == {"fast": 13}
    assert "risk" not in payload.ir["params"]
    assert payload.params["risk"] == {"max_position_pct": 0.2}


def test_input_from_instance_merges_ir_params() -> None:
    instance = SimpleNamespace(
        instance_id="inst-ir",
        runtime_kind="IR",
        plan_snapshot={"schema_version": 1},
        ir_snapshot={"schema_version": 1, "params": {"fast": 5}},
        plan_hash="p" * 64,
        compiled_hash="c" * 64,
        runtime_config=None,
        capital_slice=Decimal("100000"),
    )
    version = SimpleNamespace(
        plan={"schema_version": 1},
        ir={"schema_version": 1, "params": {"fast": 5}},
        params_schema={},
        params={"fast": 34, "risk": {"max_position_pct": 0.2}},
        plan_hash="v" * 64,
        compiled_hash="v" * 64,
        code=None,
        code_entrypoints=None,
        code_hash=None,
    )
    payload = gate.input_from_instance(instance, version)
    assert payload.ir["params"] == {"fast": 34}
    assert "risk" not in payload.ir["params"]


def test_input_from_prepared_keeps_saved_ir_params() -> None:
    prepared = SimpleNamespace(
        kind="IR",
        plan={"schema_version": 1},
        ir={"schema_version": 1, "params": {"fast": 8}},
        code=None,
        code_entrypoints=None,
        params_schema={},
        params={"fast": 8, "risk": {"max_position_pct": 0.2}},
        plan_hash="p" * 64,
        compiled_hash="c" * 64,
        code_hash=None,
    )
    payload = gate.input_from_prepared(prepared)
    assert payload.ir["params"] == {"fast": 8}
    assert "risk" not in payload.ir["params"]


def test_code_input_does_not_merge_params_into_ir() -> None:
    payload = gate.input_from_draft(
        mode="CODE",
        source_code=CODE,
        params={"fast": 8, "risk": {"max_position_pct": 0.3}},
    )
    assert payload.ir is None
    assert payload.params == {"fast": 8, "risk": {"max_position_pct": 0.3}}


# ---------------------------------------------------------------- DB 副作用


@pytest.fixture
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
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
    monkeypatch.setattr(strategy_intent_service, "database", db)
    return db


async def _seed_user(db: Database, name: str) -> models.WebUser:
    async with db.session() as session:
        user = models.WebUser(
            username=name,
            password_hash=hash_password("password8"),
            role="user",
        )
        session.add(user)
        await session.flush()
        return user


async def _seed_account(db: Database, owner_id: int) -> None:
    async with db.session() as session:
        session.add(
            models.TradeAccount(
                id=9001,
                owner_id=owner_id,
                name="acct-9001",
                broker_id="9999",
                environment="SIM",
                user_id="u-9001",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front="tcp://td",
                is_active=True,
            )
        )


async def _strategy_count(db: Database, owner_id: int) -> int:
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
    async with db.session() as session:
        return int(
            (
                await session.execute(
                    select(func.count(models.StrategyVersion.id))
                    .join(models.Strategy, models.Strategy.id == models.StrategyVersion.strategy_pk)
                    .where(models.Strategy.strategy_id == strategy_id)
                )
            ).scalar_one()
        )


async def _create_legacy(_db: Database, user: models.WebUser) -> dict[str, object]:
    return await strategy_service.create_strategy(
        name=f"stg-{user.username}",
        code=CODE,
        owner_id=int(user.id),
        is_admin=False,
        actor_name=user.username,
    )


async def _mark_code(db: Database, strategy_id: str, version: int = 1) -> None:
    async with db.session() as session:
        strategy = (
            await session.execute(
                select(models.Strategy).where(models.Strategy.strategy_id == strategy_id)
            )
        ).scalar_one()
        row = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy.id,
                    models.StrategyVersion.version == version,
                )
            )
        ).scalar_one()
        row.kind = "CODE"
        row.plan = dict(PLAN)
        row.plan_schema_version = 1
        row.plan_hash = "a" * 64


class _FailClient(_Client):
    def __init__(self) -> None:
        super().__init__(result=_failed_result())


def _failed_result() -> dict[str, object]:
    return {
        "ok": False,
        "verdict": "FAIL",
        "code": "STRATEGY_DRY_RUN_FAILED",
        "message": "策略运行检查未通过",
        "layers": {"static": {"ok": False, "duration_ms": 1}},
        "actions": [],
        "logs": [],
        "errors": [{"layer": "static", "code": "CODE_INVALID", "message": "bad"}],
        "duration_ms": 1,
        "sample": None,
    }


async def _use_client(monkeypatch: pytest.MonkeyPatch, client) -> None:
    monkeypatch.setattr(gate, "default_validation_client", lambda: client)


async def test_create_gate_failure_no_strategy(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(services, "gate-create")
    await _use_client(monkeypatch, _FailClient())
    with pytest.raises(gate.StrategyDryRunError):
        await strategy_service.create_strategy(
            name="gate-create",
            mode="CODE",
            plan=dict(PLAN),
            source_code=CODE,
            entrypoints={"demo": "Demo"},
            owner_id=int(user.id),
            is_admin=False,
            actor_name=user.username,
        )
    assert await _strategy_count(services, int(user.id)) == 0

    await _use_client(monkeypatch, _pass_client())
    created = await strategy_service.create_strategy(
        name="gate-create-ok",
        mode="CODE",
        plan=dict(PLAN),
        source_code=CODE,
        entrypoints={"demo": "Demo"},
        owner_id=int(user.id),
        is_admin=False,
        actor_name=user.username,
    )
    assert await _strategy_count(services, int(user.id)) == 1
    assert created["strategy_id"]


async def test_add_version_gate_failure_no_version(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(services, "gate-version")
    created = await _create_legacy(services, user)
    strategy_id = str(created["strategy_id"])
    assert await _version_count(services, strategy_id) == 1

    await _use_client(monkeypatch, _FailClient())
    with pytest.raises(gate.StrategyDryRunError):
        await strategy_service.add_version(
            strategy_id,
            mode="CODE",
            plan=dict(PLAN),
            source_code=CODE,
            entrypoints={"demo": "Demo"},
            owner_id=int(user.id),
            is_admin=False,
            actor_name=user.username,
        )
    assert await _version_count(services, strategy_id) == 1


async def test_start_gate_failure_keeps_stopped_and_no_risk_limits(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(services, "gate-start")
    await _seed_account(services, int(user.id))
    created = await _create_legacy(services, user)
    strategy_id = str(created["strategy_id"])
    await _mark_code(services, strategy_id)

    instance = await strategy_service.create_instance(
        strategy_id,
        version=1,
        capital_slice=Decimal("100000"),
        owner_id=int(user.id),
        is_admin=False,
    )
    instance_id = str(instance["instance_id"])

    await _use_client(monkeypatch, _FailClient())
    with pytest.raises(gate.StrategyDryRunError) as excinfo:
        await strategy_service.start_instance(
            instance_id, actor_id=int(user.id), actor_name=user.username, is_admin=False
        )
    assert excinfo.value.status_code == 422

    async with services.session() as session:
        row = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one()
        assert row.status == "STOPPED"
        assert row.risk_limits is None
        assert row.account_id is None

    # 重试幂等：gate 通过后可以正常进入 STARTING 并冻结 risk_limits。
    await _use_client(monkeypatch, _pass_client())
    started = await strategy_service.start_instance(
        instance_id, actor_id=int(user.id), actor_name=user.username, is_admin=False
    )
    assert started["status"] == "STARTING"
    async with services.session() as session:
        row = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one()
        assert row.status == "STARTING"
        assert row.risk_limits is not None


# ---------------------------------------------------------------- Redis client


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.deleted: list[str] = []

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:  # noqa: ARG002
        self.values[key] = str(value)
        return True

    async def delete(self, *keys: str) -> int:
        count = 0
        for key in keys:
            self.deleted.append(key)
            if self.values.pop(key, None) is not None:
                count += 1
        return count

    async def exists(self, key: str) -> int:
        return 1 if key in self.values else 0

    async def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    async def lpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).insert(0, str(value))
        return len(self.lists[key])

    async def aclose(self) -> None:
        return None


async def test_client_missing_worker_heartbeat_is_unavailable() -> None:
    from futures_trading.trading.infrastructure.validation_client import (
        RedisValidationClient,
        ValidationUnavailable,
    )
    from futures_trading.validation_protocol import ValidationRequest

    redis = _FakeRedis()
    client = RedisValidationClient(
        redis_url="redis://validation@example", redis_client=redis
    )
    with pytest.raises(ValidationUnavailable):
        await client.submit(ValidationRequest(request_id="rid", kind="CODE"))


async def test_client_timeout_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    from futures_trading.common.settings import settings
    from futures_trading.trading.infrastructure.validation_client import (
        RedisValidationClient,
        ValidationTimeout,
    )
    from futures_trading.validation_protocol import ValidationRequest, worker_heartbeat_key

    redis = _FakeRedis()
    redis.values[worker_heartbeat_key(settings.redis_key_prefix)] = "alive"
    monkeypatch.setattr(settings, "validation_wait_timeout_seconds", 0.05)
    monkeypatch.setattr(settings, "validation_poll_interval_seconds", 0.01)
    client = RedisValidationClient(
        redis_url="redis://validation@example", redis_client=redis
    )
    with pytest.raises(ValidationTimeout):
        await client.submit(ValidationRequest(request_id="rid", kind="CODE"))
    assert f"{settings.redis_key_prefix}:validation:req:rid" in redis.deleted


async def test_client_queue_full_is_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    from futures_trading.common.settings import settings
    from futures_trading.trading.infrastructure.validation_client import (
        RedisValidationClient,
        ValidationBusy,
    )
    from futures_trading.validation_protocol import (
        ValidationRequest,
        jobs_key,
        worker_heartbeat_key,
    )

    redis = _FakeRedis()
    redis.values[worker_heartbeat_key(settings.redis_key_prefix)] = "alive"
    redis.lists[jobs_key(settings.redis_key_prefix)] = ["pending"]
    monkeypatch.setattr(settings, "validation_max_queue", 1)
    monkeypatch.setattr(settings, "validation_busy_wait_seconds", 0.0)
    client = RedisValidationClient(
        redis_url="redis://validation@example", redis_client=redis
    )
    with pytest.raises(ValidationBusy):
        await client.submit(ValidationRequest(request_id="rid", kind="CODE"))


async def test_client_protocol_mismatch_is_unavailable() -> None:
    from futures_trading.common.settings import settings
    from futures_trading.trading.infrastructure.validation_client import (
        RedisValidationClient,
        ValidationProtocol,
    )
    from futures_trading.validation_protocol import (
        ValidationRequest,
        ValidationResponse,
        encode_response,
        response_key,
        worker_heartbeat_key,
    )

    redis = _FakeRedis()
    redis.values[worker_heartbeat_key(settings.redis_key_prefix)] = "alive"
    redis.values[response_key(settings.redis_key_prefix, "rid")] = encode_response(
        ValidationResponse(request_id="other", ok=True, result={"ok": True})
    )
    client = RedisValidationClient(
        redis_url="redis://validation@example", redis_client=redis
    )
    with pytest.raises(ValidationProtocol):
        await client.submit(ValidationRequest(request_id="rid", kind="CODE"))


async def test_client_success_cleans_response_and_request() -> None:
    from futures_trading.common.settings import settings
    from futures_trading.trading.infrastructure.validation_client import (
        RedisValidationClient,
    )
    from futures_trading.validation_protocol import (
        ValidationRequest,
        ValidationResponse,
        encode_response,
        request_key,
        response_key,
        worker_heartbeat_key,
    )

    redis = _FakeRedis()
    prefix = settings.redis_key_prefix
    redis.values[worker_heartbeat_key(prefix)] = "alive"
    redis.values[response_key(prefix, "rid")] = encode_response(
        ValidationResponse(request_id="rid", ok=True, result={"ok": True})
    )
    client = RedisValidationClient(
        redis_url="redis://validation@example", redis_client=redis
    )
    result = await client.submit(ValidationRequest(request_id="rid", kind="CODE"))
    assert result == {"ok": True}
    assert response_key(prefix, "rid") not in redis.values
    assert request_key(prefix, "rid") not in redis.values
