"""B7.2 / R-22：默认策略副本迁移（已有用户 seed、幂等、downgrade 保留用户策略）。"""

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

from futures_trading.trading.application.strategy import default_strategies as default_strategies
from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
PREVIOUS_REVISION = "a9b0c1d2e3f4"
TEMPLATE_KEY = default_strategies.DEFAULT_TEMPLATE_KEY
_USERNAME_PREFIX = "b7-mig-%"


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
            """
            DELETE FROM strategy_versions WHERE strategy_pk IN (
                SELECT id FROM strategies WHERE owner_id IN (
                    SELECT id FROM web_users WHERE username LIKE :prefix
                )
            )
            """,
            {"prefix": _USERNAME_PREFIX},
        ),
        (
            """
            DELETE FROM strategies WHERE owner_id IN (
                SELECT id FROM web_users WHERE username LIKE :prefix
            )
            """,
            {"prefix": _USERNAME_PREFIX},
        ),
        ("DELETE FROM web_users WHERE username LIKE :prefix", {"prefix": _USERNAME_PREFIX}),
    )


async def _insert_user(url: str, username: str) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        """
                        INSERT INTO web_users (
                            username, password_hash, role, status, live_enabled,
                            token_version, created_at
                        ) VALUES (
                            :username, 'x', 'admin', 'active', false, 0, now()
                        ) RETURNING id
                        """
                    ),
                    {"username": username},
                )
            ).one()
        return int(row[0])
    finally:
        await engine.dispose()


async def _insert_manual_strategy(url: str, owner_id: int, *, code: str) -> None:
    await _execute(
        url,
        (
            """
            INSERT INTO strategies (
                strategy_id, name, owner_id, type, universe, code,
                params_schema, current_version, status, created_at
            ) VALUES (
                'stg-b7-mig-manual', 'user copy', :owner_id, 'USER',
                '["rb"]'::jsonb, :code, '{}'::jsonb, 1, 'READY', now()
            )
            """,
            {"owner_id": owner_id, "code": code},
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
        await _cleanup(url)
        _alembic("upgrade", "head", url=url)


async def test_existing_users_are_seeded_once_and_upgrade_is_idempotent(
    alembic_env: str,
) -> None:
    url = alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    plain_user = await _insert_user(url, "b7-mig-plain")
    existing_user = await _insert_user(url, "b7-mig-existing")
    template = default_strategies.get_template(TEMPLATE_KEY)
    assert template is not None
    await _insert_manual_strategy(url, existing_user, code=template.code)

    _alembic("upgrade", "head", url=url)

    plain_rows = await _fetch_all(
        url,
        """
        SELECT s.source_template_key, v.version, v.params
        FROM strategies s
        JOIN strategy_versions v ON v.strategy_pk = s.id
        WHERE s.owner_id = :owner_id
        """,
        {"owner_id": plain_user},
    )
    assert len(plain_rows) == 1
    assert plain_rows[0][0] == TEMPLATE_KEY
    assert plain_rows[0][1] == 1
    assert plain_rows[0][2]["fast_window"] == 12

    existing_rows = await _fetch_all(
        url,
        """
        SELECT strategy_id, source_template_key, name
        FROM strategies WHERE owner_id = :owner_id
        """,
        {"owner_id": existing_user},
    )
    # 历史副本 code 命中模板：只回填来源列，不改名称、不新增版本。
    assert existing_rows == [("stg-b7-mig-manual", TEMPLATE_KEY, "user copy")]
    existing_versions = await _fetch_all(
        url,
        """
        SELECT count(*) FROM strategy_versions
        WHERE strategy_pk IN (
            SELECT id FROM strategies WHERE owner_id = :owner_id
        )
        """,
        {"owner_id": existing_user},
    )
    assert existing_versions[0][0] == 0

    markers = await _fetch_all(
        url,
        "SELECT default_strategy_seeded_at IS NOT NULL FROM web_users WHERE username LIKE :prefix ORDER BY username",
        {"prefix": _USERNAME_PREFIX},
    )
    assert [row[0] for row in markers] == [True, True]

    _alembic("upgrade", "head", url=url)
    counts = await _fetch_all(
        url,
        "SELECT count(*) FROM strategies WHERE owner_id IN (:plain, :existing)",
        {"plain": plain_user, "existing": existing_user},
    )
    assert counts[0][0] == 2


async def test_downgrade_drops_columns_but_keeps_user_strategies(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    user_id = await _insert_user(url, "b7-mig-downgrade")
    _alembic("upgrade", "head", url=url)
    before = await _fetch_all(
        url,
        "SELECT count(*) FROM strategies WHERE owner_id = :owner_id",
        {"owner_id": user_id},
    )
    assert before[0][0] == 1

    _alembic("downgrade", PREVIOUS_REVISION, url=url)

    columns = await _fetch_all(
        url,
        """
        SELECT table_name, column_name FROM information_schema.columns
        WHERE (table_name = 'strategies' AND column_name = 'source_template_key')
           OR (table_name = 'web_users' AND column_name = 'default_strategy_seeded_at')
        """,
    )
    assert columns == []
    after = await _fetch_all(
        url,
        "SELECT count(*) FROM strategies WHERE owner_id = :owner_id",
        {"owner_id": user_id},
    )
    assert after[0][0] == 1
    user = await _fetch_all(
        url, "SELECT count(*) FROM web_users WHERE id = :user_id", {"user_id": user_id}
    )
    assert user[0][0] == 1
