"""P2-05 迁移验证：orders 增加柜台报单时间/交易日两列（可空、可逆）。

在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test`` 库）。
只验证列存在性/可空性/downgrade 可逆；不回填、不修改任何订单状态。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
PARENT_REVISION = "d2e3f4a5b6c7"
REVISION = "a9b0c1d2e3f4"
TEST_ORDER_ID = "p205-broker-times"
NEW_COLUMNS = ("broker_insert_time", "broker_trading_day")

_INSERT_ORDER = """
INSERT INTO orders (
    order_id, idempotency_key, instance_id, contract, symbol, direction,
    "offset", quantity, price_type, status, filled_quantity, created_at, updated_at
) VALUES (
    :order_id, :idempotency_key, 'manual', 'rb2701', 'rb', 'LONG',
    'OPEN', 1, 'LIMIT', 'PENDING', 0, now(), now()
)
"""


def _alembic(*args: str, url: str) -> None:
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n"
        f"{proc.stderr}\n{proc.stdout}"
    )


async def _execute(url: str, *statements: tuple[str, dict[str, Any]]) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for sql, params in statements:
                await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _fetch_all(
    url: str, sql: str, params: dict[str, Any] | None = None
) -> list[Any]:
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
            "DELETE FROM orders WHERE order_id = :order_id",
            {"order_id": TEST_ORDER_ID},
        ),
    )


async def _column_info(url: str) -> dict[str, Any]:
    rows = await _fetch_all(
        url,
        """
        SELECT column_name, is_nullable, character_maximum_length
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'orders'
          AND column_name IN (:insert_time, :trading_day)
        """,
        {"insert_time": NEW_COLUMNS[0], "trading_day": NEW_COLUMNS[1]},
    )
    return {row.column_name: row for row in rows}


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    await _cleanup(url)
    try:
        yield url
    finally:
        await _cleanup(url)
        _alembic("upgrade", "head", url=url)


async def test_upgrade_adds_nullable_broker_time_columns(alembic_env: str) -> None:
    columns = await _column_info(alembic_env)
    assert set(columns) == set(NEW_COLUMNS)
    for column in columns.values():
        assert column.is_nullable == "YES"
    assert columns["broker_insert_time"].character_maximum_length == 64
    assert columns["broker_trading_day"].character_maximum_length == 8


async def test_existing_order_rows_keep_null_broker_times(alembic_env: str) -> None:
    """旧行（升级前已存在）两列必须为 NULL，不自动推断/回填。"""
    url = alembic_env
    await _execute(
        url,
        (
            _INSERT_ORDER,
            {"order_id": TEST_ORDER_ID, "idempotency_key": TEST_ORDER_ID},
        ),
    )
    rows = await _fetch_all(
        url,
        "SELECT broker_insert_time, broker_trading_day, status, quantity "
        "FROM orders WHERE order_id = :order_id",
        {"order_id": TEST_ORDER_ID},
    )
    assert len(rows) == 1
    assert rows[0].broker_insert_time is None
    assert rows[0].broker_trading_day is None
    # 迁移不得改变订单状态/委托量。
    assert rows[0].status == "PENDING"
    assert Decimal(str(rows[0].quantity)) == Decimal("1")


async def test_downgrade_drops_columns_and_can_upgrade_again(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", PARENT_REVISION, url=url)
    assert await _column_info(url) == {}

    versions = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert versions[0].version_num == PARENT_REVISION

    _alembic("upgrade", REVISION, url=url)
    columns = await _column_info(url)
    assert set(columns) == set(NEW_COLUMNS)
