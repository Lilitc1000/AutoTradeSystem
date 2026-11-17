"""B8-A 补丁迁移：幂等补齐 ``strategy_versions.code_entrypoints``。

覆盖：
- b8a1 stamp 为 head 但列缺失时，新迁移 upgrade 补建 ``JSONB NULL`` 并打标记；
- 列已存在（b8a1 正常创建）时 upgrade 为 no-op，不覆盖数据/不改列定义；
- downgrade 为 no-op、保留列（与 b8a1 定义一致），数据不丢；
- 列本就不存在时 downgrade 不报错；再次 upgrade 可重建。
"""

from __future__ import annotations

import json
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
PREVIOUS_REVISION = "b8a1c2d3e4f5"
NEW_REVISION = "b8b2c3d4e5f6"
STRATEGY_ID = "b8a1-fix-migration"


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


async def _column(url: str) -> Any | None:
    rows = await _fetch_all(
        url,
        """
        SELECT format_type(a.atttypid, a.atttypmod) AS column_type,
               a.attnotnull AS not_null,
               col_description(c.oid, a.attnum) AS comment
        FROM pg_attribute AS a
        JOIN pg_class AS c ON c.oid = a.attrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relname = 'strategy_versions'
          AND a.attname = 'code_entrypoints'
          AND a.attnum > 0
          AND NOT a.attisdropped
        """,
    )
    return rows[0] if rows else None


async def _drop_column(url: str) -> None:
    """模拟事故环境：revision 已到 head，但列未落库。"""
    await _execute(url, ("ALTER TABLE strategy_versions DROP COLUMN IF EXISTS code_entrypoints", {}))


async def _cleanup(url: str) -> None:
    await _execute(
        url,
        (
            "DELETE FROM strategy_versions WHERE strategy_pk IN "
            "(SELECT id FROM strategies WHERE strategy_id = :sid)",
            {"sid": STRATEGY_ID},
        ),
        ("DELETE FROM strategies WHERE strategy_id = :sid", {"sid": STRATEGY_ID}),
    )


async def _seed_version(url: str, entrypoints: dict[str, str] | None) -> None:
    await _cleanup(url)
    await _execute(
        url,
        (
            """
            INSERT INTO strategies (strategy_id, type, universe, created_at, name)
            VALUES (:sid, 'USER', '["rb"]'::jsonb, now(), 'b8a1-fix-migration')
            """,
            {"sid": STRATEGY_ID},
        ),
        (
            """
            INSERT INTO strategy_versions (strategy_pk, version, params, code_entrypoints, created_at)
            SELECT id, 1, '{}'::jsonb, CAST(:entrypoints AS jsonb), now()
            FROM strategies WHERE strategy_id = :sid
            """,
            {
                "sid": STRATEGY_ID,
                "entrypoints": None if entrypoints is None else json.dumps(entrypoints),
            },
        ),
    )


async def _entrypoints(url: str) -> Any | None:
    rows = await _fetch_all(
        url,
        "SELECT code_entrypoints FROM strategy_versions "
        "WHERE strategy_pk = (SELECT id FROM strategies WHERE strategy_id = :sid)",
        {"sid": STRATEGY_ID},
    )
    return rows[0].code_entrypoints if rows else None


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    _alembic("upgrade", "head", url=url)
    await _cleanup(url)
    try:
        yield url
    finally:
        await _cleanup(url)
        _alembic("upgrade", "head", url=url)


async def test_upgrade_recreates_missing_column_idempotently(alembic_env: str) -> None:
    """事故环境（head 已 stamp、列缺失）升级后补建 JSONB NULL 列。"""
    url = alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _drop_column(url)
    assert await _column(url) is None

    _alembic("upgrade", "head", url=url)
    column = await _column(url)
    assert column is not None
    assert column.column_type == "jsonb"
    assert column.not_null is False
    assert column.comment is None

    # 再走一轮 downgrade→upgrade：降级保留列；升级遇已存在列 no-op。
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    kept = await _column(url)
    assert kept is not None
    _alembic("upgrade", "head", url=url)
    again = await _column(url)
    assert again is not None


async def test_upgrade_keeps_existing_b8a1_column_and_data(alembic_env: str) -> None:
    """列已存在（无本迁移标记）时 upgrade 必须 no-op，保持数据与列归属。"""
    url = alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _drop_column(url)
    # 模拟 b8a1 正常建列（无标记）并已有 CODE 入口映射。
    await _execute(url, ("ALTER TABLE strategy_versions ADD COLUMN code_entrypoints jsonb", {}))
    await _seed_version(url, {"main": "MainRule"})

    _alembic("upgrade", "head", url=url)
    column = await _column(url)
    assert column is not None
    assert column.comment is None
    assert await _entrypoints(url) == {"main": "MainRule"}

    # 列属于 b8a1：本迁移降级时保留，不得删除或清空数据。
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _column(url) is not None
    assert await _entrypoints(url) == {"main": "MainRule"}


async def test_downgrade_is_noop_and_keeps_entrypoints(alembic_env: str) -> None:
    """本迁移补建的列降级时保留（b8a1 定义内），数据不丢。"""
    url = alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _drop_column(url)
    _alembic("upgrade", "head", url=url)
    await _seed_version(url, {"main": "MainRule"})

    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    column = await _column(url)
    assert column is not None
    assert column.comment is None
    assert await _entrypoints(url) == {"main": "MainRule"}

    _alembic("upgrade", "head", url=url)
    assert await _column(url) is not None


async def test_downgrade_noop_when_column_missing(alembic_env: str) -> None:
    """列本就不存在（b8a1 未建）时降级不报错。"""
    url = alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    await _drop_column(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _column(url) is None
    _alembic("upgrade", "head", url=url)
    assert await _column(url) is not None
