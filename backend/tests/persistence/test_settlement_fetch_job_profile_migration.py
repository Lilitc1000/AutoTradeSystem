"""settlement_fetch_jobs.ctp_session_profile 迁移验证（F80-D 后续）。

覆盖：
1. ``upgrade`` 新增 ``ctp_session_profile`` 列，并按 ``account_id`` join
   ``trade_accounts`` 回填当前 profile；找不到账号/空值保留默认 STANDARD；
2. profile 值可写（DAY_ONLY / STANDARD）；
3. ``downgrade`` 只删除该列，可再升级恢复。

复用 ``test_settlement_fetch_jobs_migration.py`` 的库连接/清理辅助；本文件
单独列入 ``scripts/agent/regression-mig.txt``。
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import current_head
from tests.persistence.test_settlement_fetch_jobs_migration import (
    TABLE,
    TRADING_DAY,
    _alembic_ok,
    _cleanup,
    _columns,
    _execute,
    _fetch_all,
    _insert_account,
)

pytestmark = pytest.mark.db

# e9f0 建表 + c6d7 扩 profile 后的版本；本文件验证其后的新迁移。
PARENT_REVISION = "c6d7e8f9a0b1"
PROFILE_COLUMN = "ctp_session_profile"


@pytest_asyncio.fixture
async def profile_env() -> AsyncIterator[str]:
    """从 e9f0 父 revision 重新跑一遍迁移链，确保验证 DDL 而非 create_all。"""
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    await _execute(url, f"DROP TABLE IF EXISTS {TABLE}")
    _alembic_ok("stamp", "a2b3c4d5e6f7", url=url)
    _alembic_ok("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic_ok("upgrade", "head", url=url)
        await _cleanup(url)


async def _insert_legacy_job(url: str, account_id: int) -> None:
    """按迁移前 schema 插入旧行（不含 profile 列）。"""
    await _execute(
        url,
        f"""
        INSERT INTO {TABLE} (
            account_id, trading_day, source, status, next_attempt_at, window_deadline
        ) VALUES (
            :account_id, :trading_day, 'ctp', 'PENDING', now(), now() + interval '1 day'
        )
        """,
        {"account_id": account_id, "trading_day": TRADING_DAY},
    )


@pytest.mark.asyncio
async def test_upgrade_adds_profile_column_and_backfills(profile_env: str) -> None:
    url = profile_env
    await _cleanup(url)
    day_only_id = await _insert_account(url, "mig-fetch-p1", "tcp://td-p1")
    standard_id = await _insert_account(url, "mig-fetch-p2", "tcp://td-p2")
    await _execute(
        url,
        "UPDATE trade_accounts SET ctp_session_profile = 'DAY_ONLY' WHERE id = :id",
        {"id": day_only_id},
    )
    # 模拟迁移前 schema：先删列再插入旧行，随后从 c6d7 stamp 升级。
    await _execute(url, f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS {PROFILE_COLUMN}")
    await _insert_legacy_job(url, day_only_id)
    await _insert_legacy_job(url, standard_id)
    _alembic_ok("stamp", PARENT_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)

    columns = await _columns(url)
    assert PROFILE_COLUMN in columns
    assert columns[PROFILE_COLUMN][0] == "NO"

    rows = await _fetch_all(
        url,
        f"SELECT account_id, {PROFILE_COLUMN} FROM {TABLE} ORDER BY account_id",
    )
    by_account = {int(account_id): str(profile) for account_id, profile in rows}
    assert by_account == {day_only_id: "DAY_ONLY", standard_id: "STANDARD"}


@pytest.mark.asyncio
async def test_profile_column_is_writable(profile_env: str) -> None:
    url = profile_env
    await _cleanup(url)
    account_id = await _insert_account(url, "mig-fetch-p3", "tcp://td-p3")
    await _insert_legacy_job(url, account_id)
    await _execute(
        url,
        f"UPDATE {TABLE} SET {PROFILE_COLUMN} = 'DAY_ONLY' WHERE account_id = :id",
        {"id": account_id},
    )
    rows = await _fetch_all(
        url,
        f"SELECT {PROFILE_COLUMN} FROM {TABLE} WHERE account_id = :id",
        {"id": account_id},
    )
    assert str(rows[0][0]) == "DAY_ONLY"
    await _execute(
        url,
        f"UPDATE {TABLE} SET {PROFILE_COLUMN} = 'STANDARD' WHERE account_id = :id",
        {"id": account_id},
    )
    rows = await _fetch_all(
        url,
        f"SELECT {PROFILE_COLUMN} FROM {TABLE} WHERE account_id = :id",
        {"id": account_id},
    )
    assert str(rows[0][0]) == "STANDARD"


@pytest.mark.asyncio
async def test_downgrade_drops_profile_column(profile_env: str) -> None:
    url = profile_env
    await _cleanup(url)
    _alembic_ok("downgrade", PARENT_REVISION, url=url)
    assert await _version(url) == PARENT_REVISION
    assert PROFILE_COLUMN not in await _columns(url)

    _alembic_ok("upgrade", "head", url=url)
    assert await _version(url) == current_head()
    assert PROFILE_COLUMN in await _columns(url)


async def _version(url: str) -> str:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert len(rows) == 1
    return str(rows[0].version_num)
