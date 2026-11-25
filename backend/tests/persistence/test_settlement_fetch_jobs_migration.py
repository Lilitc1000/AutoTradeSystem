"""settlement_fetch_jobs 迁移验证（Wave S3-B；W3-18）。

在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test`` 库）。
每条用例都先从父 revision 无条件重放本迁移（只 DROP ``settlement_fetch_jobs``），
确保验证的是 migration DDL 而不是 ``Base.metadata.create_all`` 建出的表。

覆盖：
1. ``upgrade head`` 新增独立表：唯一键、FK ON DELETE CASCADE、状态/trigger
   CHECK、due 索引（priority DESC）；
2. 表内无原文/凭证列（INV-S3-01）；
3. 唯一键 ``(account_id, trading_day, source)`` 阻止重复；
4. 账号删除级联删除作业；
5. 存在任何行时 ``downgrade`` fail-closed；清空后可降级删表并重建。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import current_head

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
PARENT_REVISION = "a2b3c4d5e6f7"
TABLE = "settlement_fetch_jobs"
TRADING_DAY = date(2026, 11, 3)

_INSERT_ACCOUNT = """
INSERT INTO trade_accounts (
    name, broker_id, user_id, encrypted_password, md_front, trade_front,
    created_at, updated_at
) VALUES (
    :name, '9999', :user_id, 'x', 'tcp://md', :trade_front, now(), now()
)
RETURNING id
"""

_INSERT_JOB = """
INSERT INTO settlement_fetch_jobs (
    account_id, trading_day, source, status, next_attempt_at, window_deadline
) VALUES (
    :account_id, :trading_day, :source, :status,
    now(), now() + interval '1 day'
)
RETURNING id
"""


def _alembic(*args: str, url: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        check=False,
    )


def _alembic_ok(*args: str, url: str) -> None:
    proc = _alembic(*args, url=url)
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）：\n"
        f"{proc.stderr}\n{proc.stdout}"
    )


async def _execute(url: str, sql: str, params: dict[str, Any] | None = None) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params or {})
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


async def _insert_account(url: str, user_id: str, trade_front: str) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    text(_INSERT_ACCOUNT),
                    {
                        "name": user_id,
                        "user_id": user_id,
                        "trade_front": trade_front,
                    },
                )
            ).one()
            return int(row[0])
    finally:
        await engine.dispose()


async def _insert_job(
    url: str,
    account_id: int,
    *,
    source: str = "ctp",
    status: str = "PENDING",
    day: date = TRADING_DAY,
) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    text(_INSERT_JOB),
                    {
                        "account_id": account_id,
                        "trading_day": day,
                        "source": source,
                        "status": status,
                    },
                )
            ).one()
            return int(row[0])
    finally:
        await engine.dispose()


async def _cleanup(url: str) -> None:
    await _execute(url, f"DELETE FROM {TABLE}")
    await _execute(url, "DELETE FROM trade_accounts WHERE name LIKE 'mig-fetch-%'")


async def _table_exists(url: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass('public.settlement_fetch_jobs')")
    return bool(rows and rows[0][0] is not None)


async def _columns(url: str) -> dict[str, tuple[str, str]]:
    rows = await _fetch_all(
        url,
        """
        SELECT column_name, is_nullable, data_type
        FROM information_schema.columns
        WHERE table_name = 'settlement_fetch_jobs'
        """,
    )
    return {str(name): (str(nullable), str(kind)) for name, nullable, kind in rows}


async def _constraint(url: str, name: str) -> tuple[str, str | None] | None:
    rows = await _fetch_all(
        url,
        """
        SELECT contype, confdeltype
        FROM pg_constraint
        WHERE conrelid = 'settlement_fetch_jobs'::regclass AND conname = :name
        """,
        {"name": name},
    )
    if not rows:
        return None

    def _text(value: Any) -> str | None:
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    return _text(rows[0][0]) or "", _text(rows[0][1])


async def _index_definition(url: str, name: str) -> str | None:
    rows = await _fetch_all(
        url,
        "SELECT indexdef FROM pg_indexes "
        "WHERE tablename = 'settlement_fetch_jobs' AND indexname = :name",
        {"name": name},
    )
    return str(rows[0][0]) if rows else None


async def _version(url: str) -> str:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert len(rows) == 1
    return str(rows[0].version_num)


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    await _execute(url, f"DROP TABLE IF EXISTS {TABLE}")
    _alembic_ok("stamp", PARENT_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic_ok("upgrade", "head", url=url)
        await _cleanup(url)


@pytest.mark.asyncio
async def test_upgrade_adds_table_constraints_and_index(alembic_env: str) -> None:
    url = alembic_env
    await _cleanup(url)
    assert await _table_exists(url)

    columns = await _columns(url)
    expected = {
        "id",
        "account_id",
        "trading_day",
        "source",
        "status",
        "priority",
        "attempts",
        "max_attempts",
        "next_attempt_at",
        "window_deadline",
        "lease_owner",
        "lease_expires_at",
        "trigger",
        "last_error_code",
        "last_error_msg",
        "settlement_id",
        "raw_bytes",
        "raw_sha256",
        "created_at",
        "updated_at",
    }
    assert expected <= set(columns)
    assert columns["trading_day"][1] == "date"
    assert columns["window_deadline"][1] == "timestamp with time zone"
    assert columns["status"][0] == "NO"
    assert columns["source"][0] == "NO"
    # INV-S3-01：作业表无原文/凭证列。
    assert not any("raw_text" in name or "password" in name for name in columns)

    unique = await _constraint(url, "uq_settlement_fetch_jobs")
    assert unique is not None and unique[0] == "u"
    fk = await _constraint(url, "fk_settlement_fetch_jobs_account_id_trade_accounts")
    assert fk is not None and fk[0] == "f" and fk[1] == "c"
    assert await _constraint(url, "ck_settlement_fetch_jobs_status") is not None
    assert await _constraint(url, "ck_settlement_fetch_jobs_trigger") is not None
    index = await _index_definition(url, "ix_settlement_fetch_jobs_due")
    assert index is not None
    assert "status" in index and "next_attempt_at" in index
    assert "priority DESC" in index


@pytest.mark.asyncio
async def test_unique_key_blocks_duplicate_account_day_source(alembic_env: str) -> None:
    url = alembic_env
    await _cleanup(url)
    account_id = await _insert_account(url, "mig-fetch-u1", "tcp://td-1")
    await _insert_job(url, account_id)
    with pytest.raises(IntegrityError):
        await _insert_job(url, account_id)


@pytest.mark.asyncio
async def test_account_delete_cascades_jobs(alembic_env: str) -> None:
    url = alembic_env
    await _cleanup(url)
    account_id = await _insert_account(url, "mig-fetch-u2", "tcp://td-2")
    await _insert_job(url, account_id)
    await _execute(url, "DELETE FROM trade_accounts WHERE id = :id", {"id": account_id})
    rows = await _fetch_all(
        url,
        "SELECT count(*) FROM settlement_fetch_jobs WHERE account_id = :id",
        {"id": account_id},
    )
    assert int(rows[0][0]) == 0


@pytest.mark.asyncio
async def test_downgrade_fails_closed_when_rows_present(alembic_env: str) -> None:
    url = alembic_env
    await _cleanup(url)
    account_id = await _insert_account(url, "mig-fetch-u3", "tcp://td-3")
    await _insert_job(url, account_id, status="SUCCESS")

    proc = _alembic("downgrade", PARENT_REVISION, url=url)
    assert proc.returncode != 0
    assert "downgrade 拒绝" in f"{proc.stderr}\n{proc.stdout}"
    assert await _version(url) == current_head()
    assert await _table_exists(url)

    await _execute(url, f"DELETE FROM {TABLE}")
    _alembic_ok("downgrade", PARENT_REVISION, url=url)
    assert await _version(url) == PARENT_REVISION
    assert not await _table_exists(url)
    _alembic_ok("upgrade", "head", url=url)
    assert await _version(url) == current_head()
    assert await _table_exists(url)
