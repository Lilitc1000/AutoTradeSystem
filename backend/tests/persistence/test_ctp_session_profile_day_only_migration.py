"""ctp_session_profile 增加 DAY_ONLY 的迁移验证（F80-D 续）。

在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test`` 库）。
覆盖：

1. ``upgrade head`` 后 DAY_ONLY 可写，STANDARD / SIMNOW_7X24 原值不变；
2. 非法值仍被 CHECK 拒绝；
3. ``downgrade`` 回到两值后数据原样保留，且 DAY_ONLY 不再可写；
4. 存在 DAY_ONLY 时 ``downgrade`` fail-closed，拒绝静默改写账号配置。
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
PARENT_REVISION = "e9f0a1b2c3d4"
CONSTRAINT = "ck_trade_accounts_ctp_session_profile"

_INSERT_ACCOUNT = """
INSERT INTO trade_accounts (
    name, broker_id, user_id, encrypted_password, md_front, trade_front,
    created_at, updated_at
) VALUES (
    :name, '9999', :user_id, 'x', 'tcp://md', :trade_front, now(), now()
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


async def _insert_account(url: str, suffix: str, profile: str | None = None) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    text(_INSERT_ACCOUNT),
                    {
                        "name": f"mig-day-only-{suffix}",
                        "user_id": f"mig-day-only-{suffix}",
                        "trade_front": f"tcp://mig-day-only-{suffix}",
                    },
                )
            ).one()
            account_id = int(row[0])
            if profile is not None:
                await conn.execute(
                    text(
                        "UPDATE trade_accounts SET ctp_session_profile = :profile "
                        "WHERE id = :id"
                    ),
                    {"profile": profile, "id": account_id},
                )
            return account_id
    finally:
        await engine.dispose()


async def _cleanup(url: str) -> None:
    await _execute(
        url, "DELETE FROM trade_accounts WHERE name LIKE 'mig-day-only-%'"
    )


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    try:
        yield url
    finally:
        await _cleanup(url)
        _alembic_ok("upgrade", "head", url=url)


async def test_upgrade_accepts_day_only_and_keeps_old_values(
    alembic_env: str,
) -> None:
    url = alembic_env
    standard_id = await _insert_account(url, "standard")
    simnow_id = await _insert_account(url, "simnow", "SIMNOW_7X24")
    day_only_id = await _insert_account(url, "day", "DAY_ONLY")

    rows = await _fetch_all(
        url,
        "SELECT id, ctp_session_profile FROM trade_accounts "
        "WHERE id IN (:id1, :id2, :id3) ORDER BY id",
        {"id1": standard_id, "id2": simnow_id, "id3": day_only_id},
    )
    assert [(row.id, row.ctp_session_profile) for row in rows] == [
        (standard_id, "STANDARD"),
        (simnow_id, "SIMNOW_7X24"),
        (day_only_id, "DAY_ONLY"),
    ]

    with pytest.raises(Exception, match=CONSTRAINT):
        await _execute(
            url,
            "UPDATE trade_accounts SET ctp_session_profile = 'GUESSED' "
            "WHERE id = :id",
            {"id": standard_id},
        )


async def test_downgrade_to_two_values_keeps_data_and_rejects_day_only(
    alembic_env: str,
) -> None:
    url = alembic_env
    standard_id = await _insert_account(url, "keep-standard")
    simnow_id = await _insert_account(url, "keep-simnow", "SIMNOW_7X24")

    _alembic_ok("downgrade", PARENT_REVISION, url=url)
    definition = (
        await _fetch_all(
            url,
            "SELECT pg_get_constraintdef(oid) AS definition FROM pg_constraint "
            "WHERE conrelid = 'trade_accounts'::regclass AND contype = 'c' "
            "AND pg_get_constraintdef(oid) LIKE '%ctp_session_profile%'",
        )
    )[0].definition
    assert "STANDARD" in definition and "SIMNOW_7X24" in definition
    assert "DAY_ONLY" not in definition

    rows = await _fetch_all(
        url,
        "SELECT id, ctp_session_profile FROM trade_accounts "
        "WHERE id IN (:id1, :id2) ORDER BY id",
        {"id1": standard_id, "id2": simnow_id},
    )
    assert [(row.id, row.ctp_session_profile) for row in rows] == [
        (standard_id, "STANDARD"),
        (simnow_id, "SIMNOW_7X24"),
    ]

    with pytest.raises(Exception, match=CONSTRAINT):
        await _execute(
            url,
            "UPDATE trade_accounts SET ctp_session_profile = 'DAY_ONLY' "
            "WHERE id = :id",
            {"id": standard_id},
        )

    _alembic_ok("upgrade", "head", url=url)
    await _execute(
        url,
        "UPDATE trade_accounts SET ctp_session_profile = 'DAY_ONLY' WHERE id = :id",
        {"id": standard_id},
    )
    restored = await _fetch_all(
        url,
        "SELECT ctp_session_profile FROM trade_accounts WHERE id = :id",
        {"id": standard_id},
    )
    assert restored[0].ctp_session_profile == "DAY_ONLY"


async def test_downgrade_fail_closed_when_day_only_exists(
    alembic_env: str,
) -> None:
    url = alembic_env
    day_only_id = await _insert_account(url, "fail-closed", "DAY_ONLY")

    proc = _alembic("downgrade", PARENT_REVISION, url=url)
    assert proc.returncode != 0
    assert "DAY_ONLY" in f"{proc.stderr}{proc.stdout}"

    versions = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert versions[0].version_num != PARENT_REVISION
    row = await _fetch_all(
        url,
        "SELECT ctp_session_profile FROM trade_accounts WHERE id = :id",
        {"id": day_only_id},
    )
    assert row[0].ctp_session_profile == "DAY_ONLY"

    await _cleanup(url)
    _alembic_ok("downgrade", PARENT_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)
