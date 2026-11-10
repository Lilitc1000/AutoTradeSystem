"""W12-C1-0 migration：strategies.current_version + strategy_instances.risk_limits。

在真实测试库执行 alembic（``resolve_test_db_url`` 拒绝非 _test 库）。
覆盖：加列/回填 MAX(version)、risk_limits 不回填、risk_limits 非空时
downgrade fail-closed、清理后可正常回滚。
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
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
PREVIOUS_REVISION = "c0a1b2c3d4e5"
C1_REVISION = "c1d2e3f4a5b6"
STRATEGY_ID = "stg-c1-migration"
INSTANCE_ID = "si-c1-migration"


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
            f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n"
            f"{proc.stderr}\n{proc.stdout}"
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


async def _cleanup(url: str) -> None:
    await _execute(
        url,
        (
            "DELETE FROM strategy_instances WHERE instance_id = :iid",
            {"iid": INSTANCE_ID},
        ),
        (
            "DELETE FROM strategy_versions WHERE strategy_pk IN "
            "(SELECT id FROM strategies WHERE strategy_id = :sid)",
            {"sid": STRATEGY_ID},
        ),
        ("DELETE FROM strategies WHERE strategy_id = :sid", {"sid": STRATEGY_ID}),
    )


async def _seed_strategy_with_versions(url: str) -> None:
    await _cleanup(url)
    await _execute(
        url,
        (
            """
            INSERT INTO strategies (strategy_id, type, universe, created_at, name)
            VALUES (:sid, 'USER', '["rb"]'::jsonb, now(), 'c1-migration')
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
        (
            """
            INSERT INTO strategy_versions (strategy_pk, version, params, created_at)
            SELECT id, 3, '{}'::jsonb, now() FROM strategies WHERE strategy_id = :sid
            """,
            {"sid": STRATEGY_ID},
        ),
    )


async def _seed_instance(url: str) -> None:
    await _execute(
        url,
        (
            """
            INSERT INTO strategy_instances (
                instance_id, strategy_pk, param_version, mode, status,
                subscriptions, state, capital_slice, slice_peak, daily_pnl,
                created_at, updated_at
            )
            SELECT :iid, id, 1, 'SIM', 'STOPPED',
                   '[]'::jsonb, '{}'::jsonb, 1000000, 1000000, 0, now(), now()
            FROM strategies WHERE strategy_id = :sid
            """,
            {"iid": INSTANCE_ID, "sid": STRATEGY_ID},
        ),
    )


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    await _cleanup(url)
    try:
        yield url
    finally:
        _alembic("upgrade", "head", url=url)
        await _cleanup(url)


async def test_upgrade_adds_columns_and_backfills_max_version(alembic_env: str) -> None:
    url = alembic_env
    # 回到迁移前：确认列确实由本次 migration 新增。
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    before = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name IN ('strategies', 'strategy_instances')
          AND column_name IN ('current_version', 'risk_limits')
        """,
    )
    assert before == []

    await _seed_strategy_with_versions(url)
    _alembic("upgrade", "head", url=url)

    columns = {
        row.column_name: row
        for row in await _fetch_all(
            url,
            """
            SELECT column_name, is_nullable, data_type
            FROM information_schema.columns
            WHERE (table_name = 'strategies' AND column_name = 'current_version')
               OR (table_name = 'strategy_instances' AND column_name = 'risk_limits')
            """,
        )
    }
    assert columns["current_version"].is_nullable == "YES"
    assert columns["risk_limits"].data_type == "jsonb"
    assert columns["risk_limits"].is_nullable == "YES"

    # 回填 MAX(version)=3。
    current = await _fetch_all(
        url,
        "SELECT current_version FROM strategies WHERE strategy_id = :sid",
        {"sid": STRATEGY_ID},
    )
    assert current[0].current_version == 3

    # risk_limits 不回填：历史实例保持 NULL（“未冻结”，不是无上限）。
    await _seed_instance(url)
    instance = await _fetch_all(
        url,
        "SELECT risk_limits FROM strategy_instances WHERE instance_id = :iid",
        {"iid": INSTANCE_ID},
    )
    assert instance[0].risk_limits is None


async def test_downgrade_fail_closed_when_risk_limits_present(alembic_env: str) -> None:
    url = alembic_env
    await _seed_strategy_with_versions(url)
    await _seed_instance(url)
    await _execute(
        url,
        (
            "UPDATE strategy_instances SET risk_limits = '{\"symbol_limit\": 0.3}'::jsonb "
            "WHERE instance_id = :iid",
            {"iid": INSTANCE_ID},
        ),
    )

    failed = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert failed.returncode != 0
    assert "无法回滚 c1d2e3f4a5b6" in f"{failed.stderr}\n{failed.stdout}"

    columns = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'strategy_instances' AND column_name = 'risk_limits'
        """,
    )
    assert columns

    # 人工清理风控快照后才允许降级。
    await _execute(
        url,
        (
            "UPDATE strategy_instances SET risk_limits = NULL WHERE instance_id = :iid",
            {"iid": INSTANCE_ID},
        ),
    )
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    after = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE (table_name = 'strategies' AND column_name = 'current_version')
           OR (table_name = 'strategy_instances' AND column_name = 'risk_limits')
        """,
    )
    assert after == []
    _alembic("upgrade", "head", url=url)
