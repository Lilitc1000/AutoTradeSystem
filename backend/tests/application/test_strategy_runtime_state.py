"""B8-C3：Redis 运行时当前态、状态 API source 与未声明语义。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.trading.application import (
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_service,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.application import strategy_runtime_state as state_store
from futures_trading.trading.application.strategy_live_runtime import (
    LiveRuntimeSnapshot,
    OwnershipView,
    SymbolStateSnapshot,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio

STRATEGY_ID = "stg-b8c3-state"
INSTANCE_ID = "si-b8c3-state"

PLAN = {
    "schema_version": 1,
    "source": "form_generated",
    "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
    "timeframes": {"execution": "1m", "evaluation": ["3m"]},
    "rules": [
        {
            "id": "trend",
            "name": "趋势",
            "summary": "3m 收盘价大于均线建仓",
            "execution": {"timeframe": "1m", "mode": "next_open"},
        }
    ],
}


class _FakePipeline:
    def __init__(self, store: _FakeRedis) -> None:
        self.store = store
        self.ops: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def hset(self, key: str, mapping: dict[str, Any] | None = None, **kwargs: Any) -> None:
        self.ops.append(("hset", (key,), {"mapping": mapping}))

    def expire(self, key: str, seconds: int) -> None:
        self.ops.append(("expire", (key, seconds), {}))

    def set(self, key: str, value: Any) -> None:
        self.ops.append(("set", (key, value), {}))

    async def execute(self) -> None:
        for name, args, kwargs in self.ops:
            if name == "hset":
                self.store.hashes.setdefault(args[0], {}).update(kwargs["mapping"] or {})
            elif name == "set":
                self.store.strings[args[0]] = args[1]
        self.ops.clear()


class _FakeRedis:
    def __init__(self, *, fail: bool = False) -> None:
        self.hashes: dict[str, dict[str, Any]] = {}
        self.strings: dict[str, Any] = {}
        self.fail = fail

    def pipeline(self) -> _FakePipeline:
        if self.fail:
            raise RuntimeError("redis down")
        return _FakePipeline(self)

    async def hgetall(self, key: str) -> dict[str, Any]:
        return dict(self.hashes.get(key, {}))

    async def hget(self, key: str, field: str) -> Any:
        return self.hashes.get(key, {}).get(field)

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.hashes.pop(key, None)
            self.strings.pop(key, None)

    async def aclose(self) -> None:
        return None


def _snapshot(
    *,
    phase: str | None,
    reason: str | None = None,
    with_state: bool = True,
    with_ownership: bool = True,
    last_bar_source: str | None = None,
    last_bar_ts: datetime | None = None,
    bar_blocked_reason: str | None = None,
) -> LiveRuntimeSnapshot:
    states = (
        (
            SymbolStateSnapshot(
                symbol="rb",
                rule_id="trend",
                phase=phase,
                reason=reason,
                data_gap=False,
                user_state={"phase": phase},
                last_bar_source=last_bar_source,
                last_bar_ts=last_bar_ts,
                bar_blocked_reason=bar_blocked_reason,
            ),
        )
        if with_state
        else ()
    )
    return LiveRuntimeSnapshot(
        instance_id=INSTANCE_ID,
        kind="IR",
        last_event_seq=7,
        watermark=datetime(2026, 11, 17, 9, 30),
        states=states,
        ownership=(
            (
                OwnershipView(
                    symbol="rb",
                    contract="rb2601",
                    rule_id="trend",
                    direction="LONG",
                    opened_qty=Decimal("2"),
                    remaining_qty=Decimal("1"),
                    acquired_at=datetime(2026, 11, 17, 9, 0),
                ),
            )
            if with_ownership
            else ()
        ),
        decided=(),
        recovering=False,
    )


class TestSymbolsPayload:
    async def test_undeclared_fields_are_null_and_flagged(self) -> None:
        payload = state_store.symbols_payload(
            _snapshot(phase=None, with_state=False, with_ownership=False),
            symbols=["rb", "i"],
            rule_ids=["trend"],
            account_id=7,
        )
        assert payload["rb"]["rules"]["trend"]["phase"] is None
        assert payload["rb"]["declared"]["trend.phase"] is False
        assert payload["rb"]["declared"]["trend.reason"] is False
        assert payload["rb"]["ownership"] is None
        # 不做事后 0/空串填充：未声明保持 null
        assert payload["i"]["rules"]["trend"]["machine_state"] is None

    async def test_declared_fields_and_single_rule_top_level(self) -> None:
        payload = state_store.symbols_payload(
            _snapshot(phase="HOLDING", reason="cross"),
            symbols=["rb"],
            rule_ids=["trend"],
            account_id=7,
        )
        item = payload["rb"]
        assert item["phase"] == "HOLDING"
        assert item["reason"] == "cross"
        assert "trend.phase" not in item["declared"]
        assert item["ownership"]["remaining_qty"] == "1"
        assert item["position"]["quantity"] == "1"
        assert item["updated_at"] is not None

    async def test_bar_source_fields_exposed_per_rule_and_symbol(self) -> None:
        """CTP-E：来源/时间/阻断原因同时出现在 rule 与单规则品种顶层。"""
        bar_ts = datetime(2026, 11, 17, 9, 31)
        payload = state_store.symbols_payload(
            _snapshot(
                phase="HOLDING",
                last_bar_source="tq_fallback",
                last_bar_ts=bar_ts,
                bar_blocked_reason="BAR_SOURCE_UNAVAILABLE",
            ),
            symbols=["rb"],
            rule_ids=["trend"],
            account_id=7,
        )
        entry = payload["rb"]["rules"]["trend"]
        assert entry["last_bar_source"] == "tq_fallback"
        assert entry["last_bar_ts"] == bar_ts.isoformat()
        assert entry["bar_blocked_reason"] == "BAR_SOURCE_UNAVAILABLE"
        item = payload["rb"]
        assert item["last_bar_source"] == "tq_fallback"
        assert item["last_bar_ts"] == bar_ts.isoformat()
        assert item["bar_blocked_reason"] == "BAR_SOURCE_UNAVAILABLE"
        # 正常有值时不标未声明；bar_blocked_reason 是明确状态，不进 declared。
        assert "trend.last_bar_source" not in item["declared"]
        assert "trend.bar_blocked_reason" not in item["declared"]

    async def test_missing_bar_source_is_null_and_declared(self) -> None:
        """CTP-E：无 bar/无阻断时不得伪造，缺失为 null 并标 declared=false。"""
        payload = state_store.symbols_payload(
            _snapshot(phase="HOLDING"),
            symbols=["rb"],
            rule_ids=["trend"],
            account_id=7,
        )
        entry = payload["rb"]["rules"]["trend"]
        assert entry["last_bar_source"] is None
        assert entry["last_bar_ts"] is None
        assert entry["bar_blocked_reason"] is None
        assert payload["rb"]["last_bar_source"] is None
        assert payload["rb"]["last_bar_ts"] is None
        assert payload["rb"]["bar_blocked_reason"] is None
        assert payload["rb"]["declared"]["trend.last_bar_source"] is False
        assert payload["rb"]["declared"]["trend.last_bar_ts"] is False
        assert "trend.bar_blocked_reason" not in payload["rb"]["declared"]


class TestRedisStore:
    async def test_write_read_delete_roundtrip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeRedis()
        monkeypatch.setattr(state_store, "_client", lambda: fake)
        symbols = state_store.symbols_payload(
            _snapshot(phase="HOLDING", reason="cross"),
            symbols=["rb"],
            rule_ids=["trend"],
            account_id=7,
        )
        await state_store.write_runtime_state(
            instance_id=INSTANCE_ID,
            status="RUNNING",
            runtime_kind="IR",
            plan_source="form_generated",
            last_event_seq=7,
            account_id=7,
            last_error=None,
            symbols=symbols,
        )
        cached = await state_store.read_runtime_state(INSTANCE_ID)
        assert cached is not None
        assert cached["status"] == "RUNNING"
        assert cached["runtime_kind"] == "IR"
        assert cached["last_event_seq"] == 7
        assert cached["symbols"]["rb"]["phase"] == "HOLDING"
        assert fake.strings[state_store.seq_key(INSTANCE_ID)] == 7

        await state_store.delete_runtime_state(INSTANCE_ID)
        assert await state_store.read_runtime_state(INSTANCE_ID) is None
        assert state_store.seq_key(INSTANCE_ID) not in fake.strings

    async def test_redis_failure_is_swallowed_for_write(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(state_store, "_client", lambda: _FakeRedis(fail=True))
        await state_store.write_runtime_state(
            instance_id=INSTANCE_ID,
            status="RUNNING",
            runtime_kind="IR",
            plan_source=None,
            last_event_seq=0,
            account_id=None,
            last_error=None,
            symbols={},
        )

    async def test_corrupt_cache_falls_back_to_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeRedis()
        fake.hashes[state_store.runtime_key(INSTANCE_ID)] = {
            "schema_version": "99",
            "symbols": "[]",
        }
        monkeypatch.setattr(state_store, "_client", lambda: fake)
        assert await state_store.read_runtime_state(INSTANCE_ID) is None


async def _seed_instance(db: Database) -> None:
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id=STRATEGY_ID,
            name="C3 状态",
            type="USER",
            universe=["rb", "i"],
            code="",
            params_schema={},
            current_version=1,
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        version = models.StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params={},
            code=None,
            params_schema={},
            changelog="IR",
            kind="IR",
            plan=PLAN,
            plan_schema_version=1,
            plan_hash="a" * 64,
            ir={"schema_version": 1},
            ir_schema_version=1,
            compiled_hash="b" * 64,
        )
        session.add(version)
        await session.flush()
        session.add(
            models.StrategyInstance(
                instance_id=INSTANCE_ID,
                strategy_pk=strategy.id,
                strategy_version_pk=version.id,
                param_version=1,
                status="RUNNING",
                subscriptions=[
                    {"symbol": "rb", "interval": "3m"},
                    {"symbol": "i", "interval": "3m"},
                ],
                state={},
                capital_slice=Decimal("100000"),
                slice_peak=Decimal("100000"),
                daily_pnl=Decimal("0"),
                runtime_kind="IR",
                plan_snapshot=PLAN,
                plan_hash="a" * 64,
                plan_schema_version=1,
                ir_snapshot={"schema_version": 1},
                ir_schema_version=1,
                compiled_hash="b" * 64,
                last_event_seq=7,
            )
        )


@pytest.fixture
async def state_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    return db


class TestStateApiSource:
    async def test_redis_hit_returns_source_redis_and_declared_false(
        self, state_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_instance(state_db)
        cached = {
            "symbols": {
                "rb": {
                    "ownership": None,
                    "position": None,
                    "data_gap": False,
                    "last_bars": {},
                    "rules": {
                        "trend": {
                            "machine_state": None,
                            "phase": None,
                            "reason": None,
                            "error_state": "NORMAL",
                            "data_gap": False,
                            "last_bars": {},
                            "last_event_seq": 7,
                            "updated_at": None,
                        }
                    },
                    "declared": {
                        "trend.machine_state": False,
                        "trend.phase": False,
                        "trend.reason": False,
                    },
                    "updated_at": None,
                    "phase": None,
                    "reason": None,
                }
            }
        }

        async def fake_read(_instance_id: str) -> dict[str, Any]:
            return cached

        monkeypatch.setattr(strategy_state_payload, "read_runtime_state", fake_read)
        result = await strategy_service.get_instance_state(INSTANCE_ID)
        assert result["source"] == "redis"
        assert set(result["symbols"]) == {"rb"}
        assert result["symbols"]["rb"]["declared"]["trend.phase"] is False
        # CTP-E：旧缓存缺观测字段时补齐为 null，响应结构不分 source 漂移。
        assert result["symbols"]["rb"]["last_bar_source"] is None
        assert result["symbols"]["rb"]["last_bar_ts"] is None
        assert result["symbols"]["rb"]["bar_blocked_reason"] is None
        assert result["symbols"]["rb"]["rules"]["trend"]["last_bar_source"] is None
        assert result["status"] == "RUNNING"

    async def test_redis_miss_falls_back_to_db(
        self, state_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_instance(state_db)

        async def fake_read(_instance_id: str) -> None:
            return None

        monkeypatch.setattr(strategy_state_payload, "read_runtime_state", fake_read)
        result = await strategy_service.get_instance_state(INSTANCE_ID)
        assert result["source"] == "db"
        # PLAN universe 两品种都返回，未声明规则字段为 null + declared=false
        assert set(result["symbols"]) == {"rb", "i"}
        assert result["symbols"]["i"]["rules"]["trend"]["phase"] is None
        assert result["symbols"]["i"]["declared"]["trend.phase"] is False
        # CTP-E：DB 不持久化 bar source/阻断，回源如实 null，不伪造。
        assert result["symbols"]["i"]["last_bar_source"] is None
        assert result["symbols"]["i"]["last_bar_ts"] is None
        assert result["symbols"]["i"]["bar_blocked_reason"] is None
        assert result["symbols"]["i"]["rules"]["trend"]["last_bar_source"] is None

    async def test_symbol_filter_on_redis_hit(
        self, state_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_instance(state_db)

        async def fake_read(_instance_id: str) -> dict[str, Any]:
            return {"symbols": {"rb": {"rules": {}, "declared": {}}}}

        monkeypatch.setattr(strategy_state_payload, "read_runtime_state", fake_read)
        result = await strategy_service.get_instance_state(
            INSTANCE_ID, symbol="i"
        )
        # 请求的 symbol 不在缓存 → 回源 DB，不能返回空 symbols 假装声明过
        assert result["source"] == "db"
        assert set(result["symbols"]) == {"i"}
