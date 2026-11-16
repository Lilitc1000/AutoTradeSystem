"""B8-A migration：IR 契约列/四张运行态表/旧 pending 归档/LEGACY 回填。

覆盖：
- upgrade 新增列与表、历史版本回填 LEGACY、实例 runtime_kind=LEGACY；
- 旧 ``strategy_pending_signals`` 重命名为归档表且旧名不存在；
- intent 表没有 TTL/EXPIRED 列；
- 在线实例（RUNNING/DRAINING）时 upgrade 整体 fail-closed；
- 新表/归档/契约版本/实例水位有数据时 downgrade fail-closed；
- 空数据 downgrade 恢复旧表名与旧结构。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
PREVIOUS_REVISION = "b7d2e3f4a5b6"
B8_REVISION = "b8a1c2d3e4f5"
STRATEGY_ID = "b8a-migration"
INSTANCE_ID = "b8a-instance"
PENDING_ID = "b8a-pending"
SIGNAL_ID = "b8a-signal"
NEW_TABLES = (
    "strategy_symbol_states",
    "strategy_position_ownership",
    "strategy_state_events",
    "strategy_order_intents",
)


def _alembic(*args: str, url: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check:
        assert proc.returncode == 0, (
            f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n{proc.stderr}\n{proc.stdout}"
        )
    return proc


async def _execute(url: str, *statements: tuple[str, dict[str, Any]]) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for sql, params in statements:
                await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _fetch_all(url: str, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def _table_exists(url: str, name: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name) AS oid", {"name": f"public.{name}"})
    return rows[0].oid is not None


async def _cleanup(url: str) -> None:
    """只清理本测试前缀的数据；新表/归档表按当前 schema 是否存在动态处理。"""
    for table in NEW_TABLES:
        if await _table_exists(url, table):
            await _execute(
                url,
                (f'DELETE FROM "{table}" WHERE instance_id = :iid', {"iid": INSTANCE_ID}),
            )
    for name in ("strategy_pending_signals", "strategy_pending_signals_archive"):
        if await _table_exists(url, name):
            await _execute(
                url,
                (f'DELETE FROM "{name}" WHERE pending_id = :pid', {"pid": PENDING_ID}),
            )
    await _execute(
        url,
        ("DELETE FROM strategy_instances WHERE instance_id = :iid", {"iid": INSTANCE_ID}),
        (
            "DELETE FROM strategy_versions WHERE strategy_pk IN "
            "(SELECT id FROM strategies WHERE strategy_id = :sid)",
            {"sid": STRATEGY_ID},
        ),
        ("DELETE FROM strategies WHERE strategy_id = :sid", {"sid": STRATEGY_ID}),
    )


async def _drop_stale_pending(url: str) -> None:
    """测试库的 ``Base.metadata.create_all`` 可能重建旧表；迁移测试前清掉残留。

    生产不使用 create_all，迁移后旧表名不存在；这里只清理测试库的假旧表。
    """
    if await _table_exists(url, "strategy_pending_signals"):
        await _execute(url, ("DROP TABLE strategy_pending_signals CASCADE", {}))
    if await _table_exists(url, "strategy_pending_signals_stale"):
        await _execute(url, ("DROP TABLE strategy_pending_signals_stale CASCADE", {}))


async def _stop_active_instances(url: str) -> None:
    """迁移前先停实例（迁移自身会对活动实例 fail-closed）。"""
    await _execute(
        url,
        (
            """
            UPDATE strategy_instances
            SET status = 'STOPPED'
            WHERE status IN ('STARTING', 'RECOVERING', 'RUNNING', 'DRAINING')
            """,
            {},
        ),
    )


async def _reset_for_downgrade(url: str) -> None:
    """测试库是共享的：把运行态/归档/契约快照清空后才允许 downgrade。"""
    await _execute(
        url,
        (
            """
            UPDATE strategy_instances
            SET status = 'STOPPED',
                plan_snapshot = NULL,
                plan_hash = NULL,
                plan_schema_version = NULL,
                ir_snapshot = NULL,
                ir_schema_version = NULL,
                compiled_hash = NULL,
                last_event_seq = 0,
                runtime_kind = 'LEGACY',
                runtime_config = NULL
            """,
            {},
        ),
        (
            """
            UPDATE strategy_versions
            SET kind = 'LEGACY', plan = NULL, plan_schema_version = NULL,
                plan_hash = NULL, ir = NULL, ir_schema_version = NULL,
                compiled_hash = NULL, preset_ref = NULL
            """,
            {},
        ),
    )
    for table in NEW_TABLES:
        if await _table_exists(url, table):
            await _execute(url, (f'DELETE FROM "{table}"', {}))
    for name in ("strategy_pending_signals_archive",):
        if await _table_exists(url, name):
            await _execute(url, (f'DELETE FROM "{name}"', {}))


async def _seed_strategy(url: str) -> None:
    await _cleanup(url)
    await _execute(
        url,
        (
            """
            INSERT INTO strategies (strategy_id, type, universe, created_at, name)
            VALUES (:sid, 'USER', '["rb"]'::jsonb, now(), 'b8a-migration')
            """,
            {"sid": STRATEGY_ID},
        ),
        (
            """
            INSERT INTO strategy_versions (strategy_pk, version, params, created_at)
            SELECT id, 1, '{}'::jsonb, now() FROM strategies WHERE strategy_id = :sid
            """,
            {"sid": STRATEGY_ID},
        ),
    )


async def _seed_instance(url: str, *, status: str = "STOPPED") -> None:
    await _execute(
        url,
        (
            """
            INSERT INTO strategy_instances (
                instance_id, strategy_pk, param_version, mode, status,
                subscriptions, state, capital_slice, slice_peak, daily_pnl,
                created_at, updated_at
            )
            SELECT :iid, id, 1, 'SIM', :status,
                   '[]'::jsonb, '{}'::jsonb, 1000000, 1000000, 0, now(), now()
            FROM strategies WHERE strategy_id = :sid
            """,
            {"iid": INSTANCE_ID, "status": status, "sid": STRATEGY_ID},
        ),
    )


async def _seed_pending(url: str) -> None:
    await _execute(
        url,
        (
            """
            INSERT INTO strategy_pending_signals (
                pending_id, instance_id, signal_id, symbol, contract,
                interval_minutes, direction, signal_ts, signal_bar_close,
                gap_atr_mult, gap_pct, status, expires_at, created_at, updated_at
            ) VALUES (
                :pid, :iid, :sig, 'rb', 'rb2601',
                15, 'LONG', now(), 3500,
                1.0, 0.005, 'PENDING', now() + interval '1 day', now(), now()
            )
            """,
            {"pid": PENDING_ID, "iid": INSTANCE_ID, "sig": SIGNAL_ID},
        ),
    )


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    await _stop_active_instances(url)
    _alembic("upgrade", "head", url=url)
    await _drop_stale_pending(url)
    await _reset_for_downgrade(url)
    await _cleanup(url)
    try:
        yield url
    finally:
        await _cleanup(url)
        await _stop_active_instances(url)
        _alembic("upgrade", "head", url=url)


async def test_upgrade_adds_contract_columns_backfills_legacy_and_archives_pending(
    alembic_env: str,
) -> None:
    url = alembic_env
    await _reset_for_downgrade(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _seed_strategy(url)
    await _seed_instance(url)
    await _seed_pending(url)

    _alembic("upgrade", "head", url=url)

    version_columns = {
        row.column_name
        for row in await _fetch_all(
            url,
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'strategy_versions'
            """,
        )
    }
    assert {
        "kind",
        "plan",
        "plan_schema_version",
        "plan_hash",
        "ir",
        "ir_schema_version",
        "compiled_hash",
        "preset_ref",
    } <= version_columns

    instance_columns = {
        row.column_name
        for row in await _fetch_all(
            url,
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'strategy_instances'
            """,
        )
    }
    assert {
        "plan_snapshot",
        "plan_hash",
        "plan_schema_version",
        "ir_snapshot",
        "ir_schema_version",
        "compiled_hash",
        "last_event_seq",
        "runtime_kind",
        "runtime_config",
    } <= instance_columns

    version = (
        await _fetch_all(
            url,
            "SELECT kind, plan, ir, compiled_hash FROM strategy_versions "
            "WHERE strategy_pk = (SELECT id FROM strategies WHERE strategy_id = :sid)",
            {"sid": STRATEGY_ID},
        )
    )[0]
    assert version.kind == "LEGACY"
    assert version.plan is None
    assert version.ir is None
    assert version.compiled_hash is None

    instance = (
        await _fetch_all(
            url,
            "SELECT runtime_kind, last_event_seq, runtime_config, plan_snapshot "
            "FROM strategy_instances WHERE instance_id = :iid",
            {"iid": INSTANCE_ID},
        )
    )[0]
    assert instance.runtime_kind == "LEGACY"
    assert instance.last_event_seq == 0
    assert instance.runtime_config is None
    assert instance.plan_snapshot is None

    for table in NEW_TABLES:
        assert await _table_exists(url, table)
    assert not await _table_exists(url, "strategy_pending_signals")
    assert await _table_exists(url, "strategy_pending_signals_archive")
    archived = await _fetch_all(
        url,
        "SELECT status FROM strategy_pending_signals_archive WHERE pending_id = :pid",
        {"pid": PENDING_ID},
    )
    assert [row.status for row in archived] == ["PENDING"]

    intent_columns = {
        row.column_name
        for row in await _fetch_all(
            url,
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'strategy_order_intents'
            """,
        )
    }
    assert not {name for name in intent_columns if "ttl" in name or "expire" in name}

    indexes = {
        row.indexname
        for row in await _fetch_all(
            url,
            """
            SELECT indexname FROM pg_indexes
            WHERE tablename IN (
                'strategy_symbol_states', 'strategy_position_ownership',
                'strategy_state_events', 'strategy_order_intents'
            )
            """,
        )
    }
    assert {
        "uq_strategy_symbol_states_instance_symbol_rule",
        "uq_strategy_ownership_active",
        "uq_strategy_state_events_instance_seq",
        "uq_strategy_intent_active",
    } <= indexes


async def test_ownership_and_intent_active_unique_indexes(alembic_env: str) -> None:
    url = alembic_env
    await _execute(
        url,
        (
            """
            INSERT INTO strategy_position_ownership (
                instance_id, account_id, symbol, contract, direction, rule_id,
                opened_qty, remaining_qty, acquired_at
            ) VALUES (:iid, NULL, 'rb', 'rb2601', 'LONG', 'r1', 2, 2, now())
            """,
            {"iid": INSTANCE_ID},
        ),
    )
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            (
                """
                INSERT INTO strategy_position_ownership (
                    instance_id, account_id, symbol, contract, direction, rule_id,
                    opened_qty, remaining_qty, acquired_at
                ) VALUES (:iid, NULL, 'rb', 'rb2601', 'LONG', 'r2', 1, 1, now())
                """,
                {"iid": INSTANCE_ID},
            ),
        )
    await _execute(
        url,
        (
            "UPDATE strategy_position_ownership SET released_at = now(), release_reason = 'FLAT' "
            "WHERE instance_id = :iid",
            {"iid": INSTANCE_ID},
        ),
        (
            """
            INSERT INTO strategy_position_ownership (
                instance_id, account_id, symbol, contract, direction, rule_id,
                opened_qty, remaining_qty, acquired_at
            ) VALUES (:iid, NULL, 'rb', 'rb2601', 'LONG', 'r2', 1, 1, now())
            """,
            {"iid": INSTANCE_ID},
        ),
    )

    intent_sql = """
        INSERT INTO strategy_order_intents (
            intent_id, intent_key, instance_id, account_id, rule_id, symbol,
            contract, action, direction, quantity_mode, signal_bar_close_ts,
            signal_bar_close, signal_timeframe, execution_timeframe,
            execution_open_ts, status
        ) VALUES (
            :intent_id, :intent_key, :iid, NULL, 'r1', 'rb', 'rb2601',
            'OPEN', 'LONG', 'RISK', now(), 3500, '15m', '1m', now() + interval '1 minute', 'PENDING'
        )
    """
    await _execute(url, (intent_sql, {"intent_id": "b8a-i1", "intent_key": "b8a-k1", "iid": INSTANCE_ID}))
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            (intent_sql, {"intent_id": "b8a-i2", "intent_key": "b8a-k2", "iid": INSTANCE_ID}),
        )
    await _execute(
        url,
        (
            "UPDATE strategy_order_intents SET status = 'CANCELLED' WHERE intent_id = 'b8a-i1'",
            {},
        ),
        (intent_sql, {"intent_id": "b8a-i2", "intent_key": "b8a-k2", "iid": INSTANCE_ID}),
    )


async def test_upgrade_fail_closed_when_instance_running(alembic_env: str) -> None:
    url = alembic_env
    await _reset_for_downgrade(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _seed_strategy(url)
    await _seed_instance(url, status="RUNNING")

    failed = _alembic("upgrade", "head", url=url, check=False)
    assert failed.returncode != 0
    assert f"无法执行 {B8_REVISION}" in f"{failed.stderr}\n{failed.stdout}"
    columns = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'strategy_versions' AND column_name = 'kind'
        """,
    )
    assert columns == []

    await _execute(
        url,
        ("UPDATE strategy_instances SET status = 'STOPPED' WHERE instance_id = :iid", {"iid": INSTANCE_ID}),
    )
    _alembic("upgrade", "head", url=url)


async def test_upgrade_fail_closed_when_instance_draining(alembic_env: str) -> None:
    """DRAINING 仍在消费减仓/保护单，迁移不得“边跑边迁”。"""
    url = alembic_env
    await _reset_for_downgrade(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _seed_strategy(url)
    await _seed_instance(url, status="DRAINING")

    failed = _alembic("upgrade", "head", url=url, check=False)
    assert failed.returncode != 0
    assert f"无法执行 {B8_REVISION}" in f"{failed.stderr}\n{failed.stdout}"
    assert INSTANCE_ID in f"{failed.stderr}\n{failed.stdout}"
    columns = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'strategy_versions' AND column_name = 'kind'
        """,
    )
    assert columns == []

    await _execute(
        url,
        ("UPDATE strategy_instances SET status = 'STOPPED' WHERE instance_id = :iid", {"iid": INSTANCE_ID}),
    )
    _alembic("upgrade", "head", url=url)


async def test_downgrade_fail_closed_on_runtime_data_and_restores_old_table(
    alembic_env: str,
) -> None:
    url = alembic_env
    await _seed_strategy(url)
    await _seed_instance(url)
    await _execute(
        url,
        (
            """
            INSERT INTO strategy_symbol_states (instance_id, symbol, rule_id)
            VALUES (:iid, 'rb', 'r1')
            """,
            {"iid": INSTANCE_ID},
        ),
    )
    failed = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert failed.returncode != 0
    assert "strategy_symbol_states" in f"{failed.stderr}\n{failed.stdout}"
    assert await _table_exists(url, "strategy_symbol_states")

    await _execute(url, ("DELETE FROM strategy_symbol_states WHERE instance_id = :iid", {"iid": INSTANCE_ID}))
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _table_exists(url, "strategy_pending_signals")
    assert not await _table_exists(url, "strategy_pending_signals_archive")
    for table in NEW_TABLES:
        assert not await _table_exists(url, table)
    _alembic("upgrade", "head", url=url)


async def test_downgrade_fail_closed_on_archive_and_contract_rows(alembic_env: str) -> None:
    url = alembic_env
    await _reset_for_downgrade(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _seed_strategy(url)
    await _seed_instance(url)
    await _seed_pending(url)
    _alembic("upgrade", "head", url=url)

    failed = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert failed.returncode != 0
    assert "旧 pending 归档" in f"{failed.stderr}\n{failed.stdout}"

    await _execute(url, ("DELETE FROM strategy_pending_signals_archive WHERE pending_id = :pid", {"pid": PENDING_ID}))
    await _execute(
        url,
        (
            """
            UPDATE strategy_versions
            SET kind = 'IR', plan = '{}'::jsonb, plan_schema_version = 1,
                plan_hash = repeat('a', 64), ir = '{}'::jsonb,
                ir_schema_version = 1, compiled_hash = repeat('b', 64),
                preset_ref = '{}'::jsonb
            WHERE strategy_pk = (SELECT id FROM strategies WHERE strategy_id = :sid)
            """,
            {"sid": STRATEGY_ID},
        ),
    )
    failed = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert failed.returncode != 0
    assert "PLAN/IR 契约版本" in f"{failed.stderr}\n{failed.stdout}"

    await _reset_for_downgrade(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    _alembic("upgrade", "head", url=url)


async def test_downgrade_fail_closed_on_instance_event_watermark(alembic_env: str) -> None:
    url = alembic_env
    await _seed_strategy(url)
    await _seed_instance(url)
    await _execute(
        url,
        ("UPDATE strategy_instances SET last_event_seq = 7 WHERE instance_id = :iid", {"iid": INSTANCE_ID}),
    )
    failed = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert failed.returncode != 0
    assert "事件水位" in f"{failed.stderr}\n{failed.stdout}"
    await _execute(
        url,
        ("UPDATE strategy_instances SET last_event_seq = 0 WHERE instance_id = :iid", {"iid": INSTANCE_ID}),
    )


async def test_downgrade_fail_closed_when_stale_pending_table_not_empty(
    alembic_env: str,
) -> None:
    """stale 表非空时不得静默 DROP，必须先导出/确认。"""
    url = alembic_env
    await _reset_for_downgrade(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _seed_strategy(url)
    await _seed_instance(url)
    await _seed_pending(url)
    _alembic("upgrade", "head", url=url)
    # 归档检查先过：清空归档，构造“stale 残留”场景。
    await _execute(url, ("DELETE FROM strategy_pending_signals_archive", {}))
    await _execute(
        url,
        ("DROP TABLE IF EXISTS strategy_pending_signals_stale", {}),
        (
            "CREATE TABLE strategy_pending_signals_stale (pending_id TEXT PRIMARY KEY)",
            {},
        ),
        (
            "INSERT INTO strategy_pending_signals_stale (pending_id) VALUES ('stale-1')",
            {},
        ),
    )

    failed = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert failed.returncode != 0
    assert "strategy_pending_signals_stale" in f"{failed.stderr}\n{failed.stdout}"
    assert await _table_exists(url, "strategy_pending_signals_stale")
    rows = await _fetch_all(
        url, "SELECT pending_id FROM strategy_pending_signals_stale"
    )
    assert [row.pending_id for row in rows] == ["stale-1"]

    await _execute(url, ("DELETE FROM strategy_pending_signals_stale", {}))
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _table_exists(url, "strategy_pending_signals")
    _alembic("upgrade", "head", url=url)
