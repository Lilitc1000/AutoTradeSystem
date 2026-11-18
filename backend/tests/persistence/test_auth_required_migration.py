"""账号级认证开关迁移验证：trade_accounts.auth_required。

在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test`` 库）。
本迁移只新增布尔列并默认 true：存量账号（SimNow/NSight 均不猜测）一律
保持 true，需要关闭认证的账号由使用者创建/编辑时显式设置。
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
PARENT_REVISION = "e8f9a0b1c2d3"
TEST_ACCOUNT_IDS = (501, 502)

_INSERT_ACCOUNT = """
INSERT INTO trade_accounts (
    id, owner_id, name, broker_id, user_id, encrypted_password, app_id,
    encrypted_auth_code, md_front, trade_front, is_active, created_at, updated_at
) VALUES (
    :id, NULL, :name, '9999', :user_id, 'x', :app_id,
    :auth_code, 'tcp://md', 'tcp://td', false, now(), now()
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


def _ids_sql() -> str:
    return ", ".join(str(account_id) for account_id in TEST_ACCOUNT_IDS)


async def _seed_legacy_accounts(url: str) -> None:
    """插入迁移前的账号行（此阶段还没有 auth_required 列）。"""
    await _execute(
        url,
        (f"DELETE FROM trade_accounts WHERE id IN ({_ids_sql()})", {}),
        (
            _INSERT_ACCOUNT,
            {
                "id": 501,
                "name": "SimNow 存量",
                "user_id": "u501",
                "app_id": "simnow_client_test",
                "auth_code": "x",
            },
        ),
        (
            _INSERT_ACCOUNT,
            {
                "id": 502,
                "name": "NSight 存量",
                "user_id": "u502",
                "app_id": "",
                "auth_code": "",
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
        await _execute(
            url,
            (f"DELETE FROM trade_accounts WHERE id IN ({_ids_sql()})", {}),
        )


async def test_upgrade_adds_auth_required_default_true(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", PARENT_REVISION, url=url)
    await _seed_legacy_accounts(url)
    _alembic("upgrade", "head", url=url)

    columns = await _fetch_all(
        url,
        """
        SELECT is_nullable, column_default
        FROM information_schema.columns
        WHERE table_name = 'trade_accounts' AND column_name = 'auth_required'
        """,
    )
    assert len(columns) == 1
    assert columns[0].is_nullable == "NO"
    assert "true" in str(columns[0].column_default).lower()

    rows = await _fetch_all(
        url,
        f"""
        SELECT id, auth_required
        FROM trade_accounts
        WHERE id IN ({_ids_sql()})
        ORDER BY id
        """,
    )
    # 存量账号一律默认 true，不按 broker_id/名称/前置猜测关闭认证。
    assert [(row.id, row.auth_required) for row in rows] == [(501, True), (502, True)]

    # 新行未显式给值时使用列默认 true。
    await _execute(
        url,
        (
            _INSERT_ACCOUNT,
            {
                "id": 503,
                "name": "新账号",
                "user_id": "u503",
                "app_id": "",
                "auth_code": "",
            },
        ),
    )
    defaulted = await _fetch_all(
        url, "SELECT auth_required FROM trade_accounts WHERE id = 503"
    )
    assert defaulted[0].auth_required is True

    # NSight 类账号可显式关闭认证并持久化。
    await _execute(
        url,
        ("UPDATE trade_accounts SET auth_required = false WHERE id = 502", {}),
    )
    updated = await _fetch_all(
        url, "SELECT auth_required FROM trade_accounts WHERE id = 502"
    )
    assert updated[0].auth_required is False

    await _execute(url, ("DELETE FROM trade_accounts WHERE id = 503", {}))


async def test_downgrade_drops_auth_required_column(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", PARENT_REVISION, url=url)

    columns = await _fetch_all(
        url,
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_name = 'trade_accounts' AND column_name = 'auth_required'
        """,
    )
    assert columns == []
    versions = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert versions[0].version_num == PARENT_REVISION

    # 重新升级后可逆，旧行按默认 true 回填。
    await _seed_legacy_accounts(url)
    _alembic("upgrade", "head", url=url)
    rows = await _fetch_all(
        url,
        f"SELECT auth_required FROM trade_accounts WHERE id IN ({_ids_sql()})",
    )
    assert all(row.auth_required is True for row in rows)
