"""B-016 migration：策略实例账号绑定列与 fail-closed downgrade。

在真实测试库执行 alembic（``resolve_test_db_url`` 拒绝非 _test 库）。
fixture 结束恢复 head 并清理测试行，避免影响后续测试。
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
B015_REVISION = "b015c1d2e3f4"
B016_REVISION = "b016a2b3c4d5"
STRATEGY_ID = "stg-b016-case"
ACCOUNT_ID = 91601
INSTANCE_ID = "si-b016-case"

_INSERT_STRATEGY = """
INSERT INTO strategies (strategy_id, type, universe, created_at, name)
VALUES (:strategy_id, 'USER', '["rb"]'::jsonb, now(), 'b016-case')
"""

_INSERT_ACCOUNT = """
INSERT INTO trade_accounts (
    id, name, broker_id, environment, user_id, encrypted_password,
    md_front, trade_front, is_active, created_at, updated_at
)
VALUES (
    :account_id, 'b016-case', '9999', 'SIM', 'u-b016', 'x',
    'tcp://md', 'tcp://td', FALSE, now(), now()
)
"""

_INSERT_INSTANCE = """
INSERT INTO strategy_instances (
    instance_id, strategy_pk, param_version, mode, status,
    account_id, execution_environment, bound_at,
    subscriptions, state, capital_slice, slice_peak, daily_pnl, created_at, updated_at
)
SELECT :instance_id, id, 1, 'SIM', 'STOPPED',
       :account_id, 'SIM', now(),
       '[]'::jsonb, '{}'::jsonb, 1000000, 1000000, 0, now(), now()
FROM strategies WHERE strategy_id = :strategy_id
"""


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
        ("DELETE FROM strategies WHERE strategy_id = :sid", {"sid": STRATEGY_ID}),
        ("DELETE FROM trade_accounts WHERE id = :aid", {"aid": ACCOUNT_ID}),
    )


async def _seed_bound_instance(url: str) -> None:
    await _cleanup(url)
    await _execute(
        url,
        (_INSERT_STRATEGY, {"strategy_id": STRATEGY_ID}),
        (_INSERT_ACCOUNT, {"account_id": ACCOUNT_ID}),
        (
            _INSERT_INSTANCE,
            {
                "instance_id": INSTANCE_ID,
                "strategy_id": STRATEGY_ID,
                "account_id": ACCOUNT_ID,
            },
        ),
    )


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic("upgrade", "head", url=url)
        await _cleanup(url)


async def test_upgrade_adds_binding_columns_and_constraints(alembic_env: str) -> None:
    url = alembic_env
    columns = {
        row.column_name: row
        for row in await _fetch_all(
            url,
            """
            SELECT column_name, is_nullable, data_type
            FROM information_schema.columns
            WHERE table_name = 'strategy_instances'
            """,
        )
    }
    assert {"account_id", "execution_environment", "bound_at"} <= set(columns)
    assert columns["account_id"].is_nullable == "YES"
    assert columns["execution_environment"].is_nullable == "YES"
    assert columns["bound_at"].is_nullable == "YES"

    fk = await _fetch_all(
        url,
        """
        SELECT rc.delete_rule
        FROM information_schema.referential_constraints rc
        JOIN information_schema.key_column_usage kcu
          ON kcu.constraint_name = rc.constraint_name
        WHERE rc.constraint_name = 'fk_strategy_instances_account_id'
          AND kcu.table_name = 'strategy_instances'
          AND kcu.column_name = 'account_id'
        """,
    )
    assert fk and fk[0].delete_rule == "SET NULL"

    check = await _fetch_all(
        url,
        """
        SELECT pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE conname LIKE '%ck_strategy_instances_exec_env'
        """,
    )
    assert check and "SIM" in check[0].definition and "LIVE" in check[0].definition

    index = await _fetch_all(
        url,
        "SELECT indexname FROM pg_indexes WHERE indexname = 'ix_strategy_instances_account_id'",
    )
    assert index

    default = await _fetch_all(
        url,
        """
        SELECT column_default FROM information_schema.columns
        WHERE table_name = 'strategy_instances' AND column_name = 'mode'
        """,
    )
    assert "SIM" in str(default[0].column_default)


async def test_downgrade_fail_closed_when_instances_are_bound(alembic_env: str) -> None:
    url = alembic_env
    # 只验证 b016 自身的 fail-closed：先把更新的迁移回滚掉，否则 alembic
    # 会从新 head 开始降级，失败后 alembic_version 不再停留在 b016。
    _alembic("downgrade", B016_REVISION, url=url)
    await _seed_bound_instance(url)

    failed = _alembic("downgrade", B015_REVISION, url=url, check=False)
    assert failed.returncode != 0
    assert "无法回滚 b016a2b3c4d5" in f"{failed.stderr}\n{failed.stdout}"

    version = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert version[0].version_num == B016_REVISION
    columns = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'strategy_instances'
          AND column_name IN ('account_id', 'execution_environment', 'bound_at')
        """,
    )
    assert {row.column_name for row in columns} == {
        "account_id",
        "execution_environment",
        "bound_at",
    }

    # 人工清除绑定后才允许降级：验证 downgrade 会删除三列。
    await _execute(
        url,
        (
            """
            UPDATE strategy_instances
            SET account_id = NULL, execution_environment = NULL, bound_at = NULL
            WHERE instance_id = :iid
            """,
            {"iid": INSTANCE_ID},
        ),
    )
    _alembic("downgrade", B015_REVISION, url=url)
    columns_after = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'strategy_instances'
          AND column_name IN ('account_id', 'execution_environment', 'bound_at')
        """,
    )
    assert columns_after == []
    _alembic("upgrade", "head", url=url)
