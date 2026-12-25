"""Batch A 验收 W-RU-04 + 实例 universe/API 契约（preview/snapshots/instances）。"""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from futures_trading.common.security import hash_password
from futures_trading.common.trading_calendar import next_trading_day, previous_trading_day
from futures_trading.trading.application import strategy as strategy_service
from futures_trading.trading.application.strategy.universe import resolver as universe_resolver
from futures_trading.trading.application.strategy.universe import snapshots as snapshot_store
from futures_trading.trading.domain.universe import (
    CatalogEntry,
    CatalogSnapshot,
    RawDayRow,
    SymbolBars,
    UniverseError,
    build_trading_day_window,
    compute_snapshot_hash,
    evaluate_universe,
    normalize_auto_universe,
    universe_policy_hash,
)
from futures_trading.trading.infrastructure.market_data import parquet_store
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import strategies, universe
from tests.support.strategy_db import code_contract_kwargs, patch_strategy_service_db

pytestmark = [pytest.mark.asyncio, pytest.mark.db]

AS_OF = date(2026, 1, 9)  # 周五（测试交易日历覆盖 2026）
MARKER_DATE = AS_OF
POLICY_RAW: dict[str, Any] = {
    "mode": "auto_turnover",
    "eligibility_groups": ["RETAIL"],
    "window_trading_days": 3,
    "min_avg_turnover_yuan": 100,
}
NORMALIZED_POLICY = normalize_auto_universe(POLICY_RAW)
POLICY_HASH = universe_policy_hash(NORMALIZED_POLICY)

AUTO_CODE = (
    "from futures_trading.strategy_sdk import Strategy, CodeContext, Bar\n"
    "\n"
    "class Demo(Strategy):\n"
    "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:\n"
    "        pass\n"
)
STATIC_CODE = AUTO_CODE
AUTO_PLAN: dict[str, Any] = {
    "schema_version": 1,
    "source": "custom_code",
    "universe": copy.deepcopy(NORMALIZED_POLICY),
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
async def universe_api_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_strategy_service_db(monkeypatch, db)
    return db


async def _ru_user(db: Database, username: str, *, role: str = "user") -> Any:
    async with db.session() as session:
        user = models.WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role=role,
            live_enabled=role == "admin",
        )
        session.add(user)
        await session.flush()
        await session.refresh(user)
        return user


async def _ru_make_strategy(_db: Database, user: Any, *, auto: bool = True, name: str | None = None) -> str:
    if auto:
        result = await strategy_service.create_strategy(
            name=name or "auto-strategy",
            mode="CODE",
            plan=copy.deepcopy(AUTO_PLAN),
            source_code=AUTO_CODE,
            code={"entrypoints": {"demo": "Demo"}},
            owner_id=int(user.id),
            is_admin=False,
        )
        return str(result["strategy_id"])
    result = await strategy_service.create_strategy(
        name=name or "static-strategy",
        owner_id=int(user.id),
        is_admin=False,
        **code_contract_kwargs(STATIC_CODE),
    )
    return str(result["strategy_id"])


def _ru_api_entry(symbol: str, *, group: str = "RETAIL", multiplier: Decimal = Decimal("10")) -> CatalogEntry:
    return CatalogEntry(
        symbol=symbol,
        name=f"{symbol}-name",
        exchange="SHFE",
        group=group,
        group_label="散户可做" if group == "RETAIL" else group,
        multiplier=multiplier,
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.12"),
    )


def _ru_resolution(as_of: date = AS_OF, *, volume: Decimal = Decimal("1"), catalog_suffix: str = "d") -> Any:
    """用真实测试日历 + 合成日线造一个可复现 UniverseResolution（rb 成员/ap 缺历史）。"""
    window = build_trading_day_window(as_of, 3, previous_trading_day)
    effective = next_trading_day(as_of)
    entries = [_ru_api_entry("rb"), _ru_api_entry("ap"), _ru_api_entry("i", group="GATE_100K")]
    catalog = CatalogSnapshot(
        entries={entry.symbol: entry for entry in entries},
        digest=catalog_suffix * 64,
    )
    rb_rows = tuple(RawDayRow(trading_day=day, close=Decimal("10"), volume=volume) for day in window)
    ap_rows = tuple(RawDayRow(trading_day=day, close=Decimal("10"), volume=Decimal("1")) for day in window[1:])
    bars = {
        "rb": SymbolBars(symbol="rb", rows=rb_rows, has_file=True),
        "ap": SymbolBars(symbol="ap", rows=ap_rows, has_file=True),
    }
    return evaluate_universe(
        NORMALIZED_POLICY,
        as_of=as_of,
        effective_trading_day=effective,
        window_days=window,
        catalog=catalog,
        symbol_bars=bars,
        evaluated_at=datetime(2026, 1, 9, 16, 35, tzinfo=UTC),
    )


def _ru_write_marker(root: Any, trading_day: date = MARKER_DATE) -> None:
    target = root / "universe" / "maintenance_finalized.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"trading_day": trading_day.isoformat(), "verify_ok": True}), encoding="utf-8")


def _ru_detail(exc: HTTPException) -> dict[str, Any]:
    assert isinstance(exc.detail, dict)
    return exc.detail


async def _ru_asgi_get(app: Any, path: str) -> tuple[int, bytes]:
    """最小 ASGI GET（项目环境无 httpx/TestClient）；仅验证未登录 401。"""
    messages: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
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
    status = int(next(m["status"] for m in messages if m["type"] == "http.response.start"))
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return status, body


async def test_preview_computed_has_exact_fields_and_does_not_persist(
    universe_api_db: Database, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _ru_user(universe_api_db, "preview-user")
    _ru_write_marker(tmp_path)
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(universe_resolver, "resolve_universe", lambda *_args, **_kwargs: _ru_resolution())

    result = await universe.universe_preview(
        universe.UniversePreviewIn(policy=copy.deepcopy(POLICY_RAW)),
        user,
    )
    expected_keys = {
        "policy",
        "policy_hash",
        "as_of_trading_day",
        "effective_trading_day",
        "evaluated_at",
        "catalog_digest",
        "input_digest",
        "snapshot_hash",
        "source",
        "members",
        "exclusions",
        "counts",
    }
    assert expected_keys <= set(result)
    assert result["source"] == "computed"
    assert result["policy"] == NORMALIZED_POLICY
    assert result["policy_hash"] == POLICY_HASH
    assert result["as_of_trading_day"] == "2026-01-09"
    assert result["effective_trading_day"] == "2026-01-12"
    assert result["members"][0]["symbol"] == "rb"
    assert result["members"][0]["total_turnover_yuan"] == "300"
    assert result["members"][0]["avg_turnover_yuan"] == "100"
    assert result["members"][0]["group"] == "RETAIL"
    assert result["exclusions"][0]["symbol"] == "ap"
    assert result["exclusions"][0]["reason_code"] == "INSUFFICIENT_HISTORY"
    assert result["exclusions"][0]["missing_days"] == ["2026-01-07"]
    assert result["counts"] == {
        "registered": 3,
        "in_selected_groups": 2,
        "evaluated": 1,
        "members": 1,
        "excluded": 1,
    }
    serialized = json.dumps(result, ensure_ascii=False)
    for forbidden in ("account_id", "owner_id", "username"):
        assert forbidden not in serialized
    async with universe_api_db.session() as session:
        assert (await session.execute(select(func.count()).select_from(models.UniverseSnapshot))).scalar_one() == 0
        assert (await session.execute(select(func.count()).select_from(models.UniverseSnapshotItem))).scalar_one() == 0


async def test_preview_returns_stored_when_snapshot_exists_and_same_hash(
    universe_api_db: Database, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _ru_user(universe_api_db, "stored-user")
    _ru_write_marker(tmp_path)
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    resolution = _ru_resolution()
    async with universe_api_db.session() as session:
        row, created = await snapshot_store.store_resolution(session, resolution)
        assert created is True
        stored_id = int(row.id)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("stored preview should not recompute")

    monkeypatch.setattr(universe_resolver, "resolve_universe", _boom)
    result = await universe.universe_preview(
        universe.UniversePreviewIn(policy=copy.deepcopy(POLICY_RAW), as_of_trading_day="2026-01-09"),
        user,
    )
    assert result["source"] == "stored"
    assert result["snapshot_hash"] == resolution.snapshot_hash
    assert result["members"] == [dict(item) for item in resolution.members]
    assert result["exclusions"] == [dict(item) for item in resolution.exclusions]
    assert result["counts"] == resolution.counts
    assert result["evaluated_at"] == "2026-01-09T16:35:00+00:00"
    scores = [
        {
            "symbol": item["symbol"],
            "total_turnover_yuan": item["total_turnover_yuan"],
            "observed_days": item["observed_days"],
        }
        for item in result["members"]
    ]
    recomputed = compute_snapshot_hash(
        policy_hash=result["policy_hash"],
        as_of=date.fromisoformat(result["as_of_trading_day"]),
        effective=date.fromisoformat(result["effective_trading_day"]),
        catalog_digest_value=result["catalog_digest"],
        input_digest=result["input_digest"],
        members=result["members"],
        exclusions=[{"symbol": item["symbol"], "code": item["reason_code"]} for item in result["exclusions"]],
        scores=scores,
    )
    assert recomputed == result["snapshot_hash"]
    async with universe_api_db.session() as session:
        assert (await session.execute(select(func.count()).select_from(models.UniverseSnapshot))).scalar_one() == 1
        assert stored_id > 0


async def test_preview_defaults_to_latest_snapshot_when_no_marker(
    universe_api_db: Database, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _ru_user(universe_api_db, "fallback-user")
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    resolution = _ru_resolution()
    async with universe_api_db.session() as session:
        await snapshot_store.store_resolution(session, resolution)
    result = await universe.universe_preview(universe.UniversePreviewIn(policy=copy.deepcopy(POLICY_RAW)), user)
    assert result["source"] == "stored"
    assert result["as_of_trading_day"] == "2026-01-09"


async def test_preview_invalid_as_of_not_ready_and_data_unavailable_mapping(
    universe_api_db: Database, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _ru_user(universe_api_db, "errors-user")
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    # 1) 无 marker、无 snapshot → 422 UNIVERSE_DATA_NOT_READY
    with pytest.raises(HTTPException) as excinfo:
        await universe.universe_preview(universe.UniversePreviewIn(policy=copy.deepcopy(POLICY_RAW)), user)
    assert excinfo.value.status_code == 422
    assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_DATA_NOT_READY"

    # 2) 非交易日 as_of → 422 UNIVERSE_AS_OF_INVALID
    _ru_write_marker(tmp_path)
    with pytest.raises(HTTPException) as excinfo:
        await universe.universe_preview(
            universe.UniversePreviewIn(policy=copy.deepcopy(POLICY_RAW), as_of_trading_day="2026-01-10"),
            user,
        )
    assert excinfo.value.status_code == 422
    assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_AS_OF_INVALID"

    # 3) as_of 晚于最新 finalized 日 → 422 UNIVERSE_AS_OF_INVALID
    with pytest.raises(HTTPException) as excinfo:
        await universe.universe_preview(
            universe.UniversePreviewIn(policy=copy.deepcopy(POLICY_RAW), as_of_trading_day="2026-01-12"),
            user,
        )
    assert excinfo.value.status_code == 422
    assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_AS_OF_INVALID"

    # 4) 数据根不可用 → 503 UNIVERSE_DATA_UNAVAILABLE
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path / "missing-root")
    with pytest.raises(HTTPException) as excinfo:
        await universe.universe_preview(universe.UniversePreviewIn(policy=copy.deepcopy(POLICY_RAW)), user)
    assert excinfo.value.status_code == 503
    assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_DATA_UNAVAILABLE"

    # 5) evaluated_count==0（resolver 抛出）→ 503
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)

    def _no_eval(*_args: Any, **_kwargs: Any) -> Any:
        raise UniverseError("UNIVERSE_DATA_UNAVAILABLE", "evaluated_count=0", status_code=503)

    monkeypatch.setattr(universe_resolver, "resolve_universe", _no_eval)
    with pytest.raises(HTTPException) as excinfo:
        await universe.universe_preview(universe.UniversePreviewIn(policy=copy.deepcopy(POLICY_RAW)), user)
    assert excinfo.value.status_code == 503
    assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_DATA_UNAVAILABLE"


async def test_preview_policy_errors_are_422_universe_codes(
    universe_api_db: Database, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _ru_user(universe_api_db, "policy-user")
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    _ru_write_marker(tmp_path)
    bad = copy.deepcopy(POLICY_RAW)
    bad["eligibility_groups"] = ["UNKNOWN"]
    with pytest.raises(HTTPException) as excinfo:
        await universe.universe_preview(universe.UniversePreviewIn(policy=bad), user)
    assert excinfo.value.status_code == 422
    assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_GROUP_UNSUPPORTED"
    assert _ru_detail(excinfo.value)["path"] == "/policy/eligibility_groups/0"
    with pytest.raises(HTTPException) as excinfo:
        await universe.universe_preview(universe.UniversePreviewIn(policy=None), user)
    assert excinfo.value.status_code == 422
    assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_POLICY_INVALID"


async def test_snapshots_list_detail_and_filters(universe_api_db: Database) -> None:
    user = await _ru_user(universe_api_db, "snap-user")
    r1 = _ru_resolution(date(2026, 1, 9))
    r2 = _ru_resolution(date(2026, 1, 8))
    async with universe_api_db.session() as session:
        row1, _ = await snapshot_store.store_resolution(session, r1)
        row2, _ = await snapshot_store.store_resolution(session, r2)
        id1, id2 = int(row1.id), int(row2.id)

    listed = await universe.universe_snapshots(user, policy_hash=None, as_of=None, limit=None)
    assert [item["id"] for item in listed["snapshots"]] == [id1, id2]
    assert listed["snapshots"][0]["as_of_trading_day"] == "2026-01-09"
    assert listed["snapshots"][0]["member_count"] == 1
    assert listed["snapshots"][0]["candidate_count"] == 2

    filtered = await universe.universe_snapshots(user, policy_hash=POLICY_HASH, as_of="2026-01-08", limit="10")
    assert [item["id"] for item in filtered["snapshots"]] == [id2]
    other = await universe.universe_snapshots(user, policy_hash="f" * 64, as_of=None, limit="10")
    assert other["snapshots"] == []

    detail = await universe.universe_snapshot_detail(str(id1), user)
    assert detail["id"] == id1
    assert detail["snapshot_hash"] == r1.snapshot_hash
    assert detail["members"] == [dict(item) for item in r1.members]
    assert [item["symbol"] for item in detail["items"]] == ["ap", "i", "rb"]
    assert detail["bars"]["rb"][0]["trading_day"] == "2026-01-07"
    assert detail["scores"][0]["symbol"] == "rb"
    assert detail["scores"][0]["total_turnover_yuan"] == "300"
    assert detail["exclusions"][0]["symbol"] == "ap"
    assert detail["counts"]["evaluated"] == 1
    rb_item = next(item for item in detail["items"] if item["symbol"] == "rb")
    assert rb_item["decision"] == "MEMBER" and rb_item["total_turnover_yuan"] == "300"
    assert rb_item["threshold_yuan"] == "300"
    assert len(rb_item["input_digest"]) == 64 and len(rb_item["window_bars"]) == 3

    for bad_id in ("999999", "0", "abc"):
        with pytest.raises(HTTPException) as excinfo:
            await universe.universe_snapshot_detail(bad_id, user)
        assert excinfo.value.status_code == 404
    for kwargs in (
        {"policy_hash": "not-a-hash", "as_of": None, "limit": None},
        {"policy_hash": None, "as_of": "not-a-date", "limit": None},
        {"policy_hash": None, "as_of": None, "limit": "0"},
        {"policy_hash": None, "as_of": None, "limit": "201"},
    ):
        with pytest.raises(HTTPException) as excinfo:
            await universe.universe_snapshots(user, **kwargs)
        assert excinfo.value.status_code == 404


# ---------------------------------------------------------------- snapshot 幂等/不可变
async def test_store_resolution_is_idempotent_and_immutable(universe_api_db: Database) -> None:
    r1 = _ru_resolution(volume=Decimal("1"))
    r2 = _ru_resolution(volume=Decimal("2"))
    async with universe_api_db.session() as session:
        row_a, created_a = await snapshot_store.store_resolution(session, r1)
        row_b, created_b = await snapshot_store.store_resolution(session, r1)
        assert created_a is True
        assert created_b is False
        assert int(row_a.id) == int(row_b.id)
    async with universe_api_db.session() as session:
        before = await session.get(models.UniverseSnapshot, int(row_a.id))
        assert before is not None
        assert before.members[0]["total_turnover_yuan"] == "300"
        items_before = await snapshot_store.load_snapshot_items(session, int(row_a.id))
        assert len(items_before) == len(r1.items)

    async with universe_api_db.session() as session:
        row_c, created_c = await snapshot_store.store_resolution(session, r2)
        assert created_c is False
        assert int(row_c.id) == int(row_a.id)
        assert row_c.snapshot_hash == r1.snapshot_hash != r2.snapshot_hash
        items_after = await snapshot_store.load_snapshot_items(session, int(row_a.id))
        assert len(items_after) == len(items_before)
        assert row_c.members[0]["total_turnover_yuan"] == "300"

    async with universe_api_db.session() as session:
        row_d, created_d = await snapshot_store.store_resolution(session, _ru_resolution(date(2026, 1, 8)))
        assert created_d is True
        assert int(row_d.id) != int(row_a.id)
        count = (await session.execute(select(func.count()).select_from(models.UniverseSnapshot))).scalar_one()
        assert count == 2
        item_count = (await session.execute(select(func.count()).select_from(models.UniverseSnapshotItem))).scalar_one()
        assert item_count == 2 * len(r1.items)


async def test_store_resolution_concurrent_only_one_snapshot(universe_api_db: Database) -> None:
    import asyncio

    r1 = _ru_resolution()
    r2 = _ru_resolution(volume=Decimal("2"))

    async def _store(res: Any) -> tuple[int, bool]:
        async with universe_api_db.session() as session:
            row, created = await snapshot_store.store_resolution(session, res)
            return int(row.id), created

    results = await asyncio.gather(_store(r1), _store(r2))
    ids = {item[0] for item in results}
    assert len(ids) == 1
    assert sorted(item[1] for item in results) == [False, True]
    async with universe_api_db.session() as session:
        assert (await session.execute(select(func.count()).select_from(models.UniverseSnapshot))).scalar_one() == 1
        assert (await session.execute(select(func.count()).select_from(models.UniverseSnapshotItem))).scalar_one() == 3


async def test_auto_instance_create_universe_state_and_list_fields(universe_api_db: Database) -> None:
    alice = await _ru_user(universe_api_db, "alice")
    auto_strategy_id = await _ru_make_strategy(universe_api_db, alice, auto=True)
    static_strategy_id = await _ru_make_strategy(universe_api_db, alice, auto=False)

    auto_created = await strategies.new_instance(
        auto_strategy_id,
        strategies.InstanceCreate(version=1, capital_slice=Decimal("100000")),
        alice,
    )
    assert auto_created["universe_mode"] == "auto_turnover"
    assert auto_created["universe_status"] == "BLOCKED"
    assert auto_created["subscriptions"] == []
    auto_id = auto_created["instance_id"]
    runtime_config = auto_created["runtime_config"]
    assert runtime_config["universe"] == {"mode": "auto_turnover", "policy": NORMALIZED_POLICY}
    assert "symbols" not in json.dumps(runtime_config)
    assert runtime_config["evaluation_timeframes"] == ["15m"]
    assert runtime_config["execution_timeframe"] == "1m"

    static_created = await strategies.new_instance(
        static_strategy_id,
        strategies.InstanceCreate(version=1, capital_slice=Decimal("100000")),
        alice,
    )
    assert static_created["universe_mode"] == "symbols"
    assert static_created["universe_status"] is None
    assert static_created["runtime_config"]["universe"] == {"mode": "symbols", "symbols": ["rb"]}

    async with universe_api_db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, auto_id)
        assert state is not None
        assert state.policy_hash == POLICY_HASH
        assert state.policy == NORMALIZED_POLICY
        assert state.active_symbols == [] and state.exit_only_symbols == []
        assert state.staged_members == [] and state.staged_removed == []
        assert state.entry_blocked is True
        assert state.entry_blocked_reason == "UNIVERSE_SNAPSHOT_MISSING"
        assert state.initial_seed_allowed is True
        assert state.revision == 0
        assert state.current_application_id is None and state.staged_application_id is None
        assert await session.get(models.StrategyInstanceUniverse, static_created["instance_id"]) is None

    listed = await strategies.instances(alice)
    rows = {item["instance_id"]: item for item in listed["instances"]}
    assert rows[auto_id]["universe_mode"] == "auto_turnover"
    assert rows[auto_id]["universe_status"] == "BLOCKED"
    assert rows[static_created["instance_id"]]["universe_mode"] == "symbols"
    assert rows[static_created["instance_id"]]["universe_status"] is None


async def test_auto_instance_rejects_client_subscriptions(universe_api_db: Database) -> None:
    alice = await _ru_user(universe_api_db, "alice-subs")
    auto_strategy_id = await _ru_make_strategy(universe_api_db, alice, auto=True)
    with pytest.raises(HTTPException) as excinfo:
        await strategies.new_instance(
            auto_strategy_id,
            strategies.InstanceCreate(version=1, subscriptions=[{"symbol": "rb", "interval": "15m"}]),
            alice,
        )
    assert excinfo.value.status_code == 422
    assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_SUBSCRIPTIONS_DERIVED"
    assert _ru_detail(excinfo.value)["path"] == "/subscriptions"
    async with universe_api_db.session() as session:
        assert (await session.execute(select(func.count()).select_from(models.StrategyInstance))).scalar_one() == 0
        assert (
            await session.execute(select(func.count()).select_from(models.StrategyInstanceUniverse))
        ).scalar_one() == 0


async def test_instance_universe_and_history_for_auto_static_owner_admin(universe_api_db: Database) -> None:
    alice = await _ru_user(universe_api_db, "alice-u")
    bob = await _ru_user(universe_api_db, "bob-u")
    admin = await _ru_user(universe_api_db, "admin-u", role="admin")
    auto_strategy_id = await _ru_make_strategy(universe_api_db, alice, auto=True)
    static_strategy_id = await _ru_make_strategy(universe_api_db, alice, auto=False)
    auto = await strategies.new_instance(auto_strategy_id, strategies.InstanceCreate(version=1), alice)
    static = await strategies.new_instance(static_strategy_id, strategies.InstanceCreate(version=1), alice)
    auto_id = auto["instance_id"]
    static_id = static["instance_id"]

    data = await universe.instance_universe(auto_id, alice)
    assert data["universe_mode"] == "auto_turnover"
    assert data["active"] == [] and data["exit_only"] == [] and data["staged"] == []
    assert data["entry_blocked"] is True
    assert data["entry_blocked_reason"] == "UNIVERSE_SNAPSHOT_MISSING"
    assert data["current"] is None and data["pending"] is None
    assert data["released"] == []
    assert data["subscriptions"] == []
    assert data["revision"] == 0
    assert data["last_evaluated_for"] is None
    assert data["policy"] == NORMALIZED_POLICY
    assert data["policy_hash"] == POLICY_HASH

    assert (await universe.instance_universe(auto_id, admin))["instance_id"] == auto_id
    with pytest.raises(HTTPException) as excinfo:
        await universe.instance_universe(auto_id, bob)
    assert excinfo.value.status_code == 404
    with pytest.raises(HTTPException) as excinfo:
        await universe.instance_universe("si-missing", alice)
    assert excinfo.value.status_code == 404

    for call in (
        lambda: universe.instance_universe(static_id, alice),
        lambda: universe.instance_universe_history(static_id, alice, 50),
    ):
        with pytest.raises(HTTPException) as excinfo:
            await call()
        assert excinfo.value.status_code == 422
        assert _ru_detail(excinfo.value)["code"] == "UNIVERSE_NOT_APPLICABLE"

    history = await universe.instance_universe_history(auto_id, alice, 50)
    assert history["universe_mode"] == "auto_turnover"
    assert history["applications"] == []
    assert history["releases"] == []
    assert history["limit"] == 50
    with pytest.raises(HTTPException) as excinfo:
        await universe.instance_universe_history(auto_id, bob, 50)
    assert excinfo.value.status_code == 404


async def test_instance_universe_reads_applications_and_releases_from_db(universe_api_db: Database) -> None:
    alice = await _ru_user(universe_api_db, "alice-state")
    auto_strategy_id = await _ru_make_strategy(universe_api_db, alice, auto=True)
    created = await strategies.new_instance(auto_strategy_id, strategies.InstanceCreate(version=1), alice)
    instance_id = created["instance_id"]
    resolution = _ru_resolution()
    async with universe_api_db.session() as session:
        snapshot_row, _ = await snapshot_store.store_resolution(session, resolution)
        snapshot_id = int(snapshot_row.id)
        current = models.StrategyInstanceUniverseApplication(
            instance_id=instance_id,
            snapshot_id=snapshot_id,
            policy_hash=POLICY_HASH,
            as_of_trading_day=date(2026, 1, 9),
            effective_trading_day=date(2026, 1, 12),
            status="APPLIED",
            target_members=["rb"],
            applied_active=["rb"],
            applied_exit_only=[],
            applied_at=datetime(2026, 1, 12, 9, 0, tzinfo=UTC),
        )
        pending = models.StrategyInstanceUniverseApplication(
            instance_id=instance_id,
            snapshot_id=None,
            policy_hash=POLICY_HASH,
            as_of_trading_day=date(2026, 1, 12),
            effective_trading_day=date(2026, 1, 13),
            status="PENDING",
            target_members=["rb", "ap"],
            applied_exit_only=["cu"],
            reason="pending_stage",
        )
        release = models.StrategyInstanceUniverseRelease(
            instance_id=instance_id,
            symbol="cu",
            removed_effective_day=date(2026, 1, 12),
            released_at=datetime(2026, 1, 12, 14, 30, tzinfo=UTC),
            reason="UNIVERSE_REMOVED",
        )
        session.add_all([current, pending, release])
        await session.flush()
        state = await session.get(models.StrategyInstanceUniverse, instance_id)
        assert state is not None
        state.current_application_id = int(current.id)
        state.staged_application_id = int(pending.id)
        state.active_symbols = ["rb"]
        state.exit_only_symbols = ["cu"]
        state.staged_members = ["rb", "ap"]
        state.staged_removed = ["cu"]
        state.entry_blocked = False
        state.entry_blocked_reason = None
        state.initialized_at = datetime(2026, 1, 12, 9, 0, tzinfo=UTC)
        state.last_evaluated_for = date(2026, 1, 12)
        state.revision = 3

    data = await universe.instance_universe(instance_id, alice)
    assert data["active"] == ["rb"]
    assert data["exit_only"] == ["cu"]
    assert data["staged"] == ["ap", "rb"]
    assert data["entry_blocked"] is False
    assert data["revision"] == 3
    assert data["last_evaluated_for"] == "2026-01-12"
    assert data["initialized_at"] == "2026-01-12T09:00:00+00:00"
    assert data["initial_seed_allowed"] is True
    assert data["current"]["status"] == "APPLIED"
    assert data["current"]["members"] == [dict(item) for item in resolution.members]
    assert data["current"]["scores"][0]["symbol"] == "rb"
    assert data["current"]["entered"] == ["rb"] and data["current"]["removed"] == []
    assert data["pending"]["status"] == "PENDING"
    assert data["pending"]["entered"] == ["ap"]
    assert data["pending"]["removed"] == []
    assert data["pending"]["target_members"] == ["ap", "rb"]
    assert data["released"] == [
        {
            "symbol": "cu",
            "removed_effective_day": "2026-01-12",
            "released_at": "2026-01-12T14:30:00+00:00",
            "reason": "UNIVERSE_REMOVED",
        }
    ]
    history = await universe.instance_universe_history(instance_id, alice, 1)
    assert len(history["applications"]) == 1
    assert history["applications"][0]["effective_trading_day"] == "2026-01-13"
    assert len(history["releases"]) == 1


async def test_auto_instance_quota_skips_subscription_symbols_but_counts_instances(universe_api_db: Database) -> None:
    bob = await _ru_user(universe_api_db, "quota-bob")
    auto_strategy_id = await _ru_make_strategy(universe_api_db, bob, auto=True)
    async with universe_api_db.session() as session:
        session.add(
            models.UserQuota(
                user_id=int(bob.id),
                max_strategies=10,
                max_versions_per_strategy=10,
                max_instances=1,
                max_live_instances=1,
                max_daily_backtests=10,
                max_symbols_per_instance=0,  # auto 不计动态品种；static 仍会校验
            )
        )
    first = await strategies.new_instance(auto_strategy_id, strategies.InstanceCreate(version=1), bob)
    assert first["universe_mode"] == "auto_turnover"
    with pytest.raises(HTTPException) as excinfo:
        await strategies.new_instance(auto_strategy_id, strategies.InstanceCreate(version=1), bob)
    assert excinfo.value.status_code == 422
    assert "实例数量" in str(excinfo.value.detail)


# ---------------------------------------------------------------- auto policy 暴露/校验
async def test_plan_validate_detail_and_create_expose_auto_policy(universe_api_db: Database) -> None:
    alice = await _ru_user(universe_api_db, "policy-owner")
    plan_result = await strategies.validate_plan_endpoint(
        strategies.PlanValidateRequest(plan=copy.deepcopy(AUTO_PLAN), mode="custom_code", entrypoints=["demo"]),
        alice,
    )
    assert plan_result["valid"] is True
    assert plan_result["universe_policy"] == NORMALIZED_POLICY
    assert plan_result["policy_hash"] == POLICY_HASH
    assert plan_result["dynamic_required_data"] is True
    assert plan_result["required_data"] == []
    assert plan_result["normalized_plan"]["universe"] == NORMALIZED_POLICY

    created = await strategies.create(
        strategies.StrategyCreate(
            name="auto-api",
            mode="CODE",
            plan=copy.deepcopy(AUTO_PLAN),
            source_code=AUTO_CODE,
            code={"entrypoints": {"demo": "Demo"}},
        ),
        alice,
    )
    assert created["universe_policy"] == NORMALIZED_POLICY
    assert created["policy_hash"] == POLICY_HASH
    assert created["dynamic_required_data"] is True
    assert created["universe_mode"] == "auto_turnover"
    assert created["plan"]["universe"] == NORMALIZED_POLICY
    assert created["universe"] == []
    version = created["versions"][0]
    assert version["plan"]["universe"] == NORMALIZED_POLICY
    assert version["universe_policy"] == NORMALIZED_POLICY
    assert version["policy_hash"] == POLICY_HASH
    detail = await strategies.detail(str(created["strategy_id"]), alice)
    assert detail["plan"]["universe"] == NORMALIZED_POLICY
    assert detail["universe_policy"] == NORMALIZED_POLICY
    assert detail["universe_mode"] == "auto_turnover"
    assert detail["dynamic_required_data"] is True

    static = await strategies.create(
        strategies.StrategyCreate(
            name="static-api",
            mode="CODE",
            plan=code_contract_kwargs(STATIC_CODE)["plan"],
            source_code=STATIC_CODE,
            code=code_contract_kwargs(STATIC_CODE)["code"],
        ),
        alice,
    )
    assert static["universe_policy"] is None
    assert static["dynamic_required_data"] is False
    assert static["universe_mode"] == "symbols"
    assert static["universe"] == ["rb"]


# ---------------------------------------------------------------- 鉴权/目录
async def test_unauthenticated_catalog_returns_401() -> None:
    from futures_trading.processes import api_dashboard

    status, body = await _ru_asgi_get(api_dashboard.app, "/api/universe/catalog")
    assert status == 401
    assert body


async def test_catalog_exposes_groups_defaults_bounds_and_no_default40() -> None:
    user = SimpleNamespace(id=1, role="user", username="catalog-user")
    data = await universe.universe_catalog(user)
    assert [group["value"] for group in data["groups"]] == ["RETAIL", "GATE_100K", "GATE_500K", "UNKNOWN"]
    assert next(g for g in data["groups"] if g["value"] == "UNKNOWN")["selectable"] is False
    retail = next(g for g in data["groups"] if g["value"] == "RETAIL")
    assert "散户可做" in retail["label"] and "无交易所适当性门槛" in retail["label"]
    assert data["default_policy"]["mode"] == "auto_turnover"
    assert data["default_policy"]["eligibility_groups"] == ["RETAIL"]
    assert data["default_policy"]["window_trading_days"] == 20
    assert data["default_policy"]["min_avg_turnover_yuan"] == 2_000_000_000
    assert data["bounds"]["window_trading_days"] == {"min": 1, "max": 250}
    assert data["bounds"]["min_avg_turnover_yuan"] == {"min": 1, "max": 10**15}
    assert data["eligibility"]["effective_date"] == "2026-11-15"
    assert data["eligibility"]["source_urls"]
    serialized = json.dumps(data, ensure_ascii=False).lower()
    assert "default40" not in serialized
    assert "default_pool" not in serialized
