"""CTP-D 迁移：``protective_orders.trigger_quote_source/ts`` 加列与降级纪律。

覆盖：upgrade 建两列（来源 VARCHAR(16) NULL + 值域 CHECK，时间 TIMESTAMPTZ
NULL）；有触发来源证据时 downgrade fail-closed（F-108 审计证据不得静默丢弃）；
清空后 downgrade 删列、再次 upgrade 可重建。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
PREVIOUS_REVISION = "a1b2c3d4e5f7"
NEW_REVISION = "c2d3e4f5a6b7"
USERNAME = "ctp-d-migration-owner"
PROTECTIVE_ID = "po-ctp-d-migration"


def _alembic(
    *args: str, url: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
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


async def _scalar(url: str, sql: str, params: dict[str, Any] | None = None) -> Any:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql), params or {})).scalar()
    finally:
        await engine.dispose()


async def _columns(url: str) -> dict[str, tuple[str, int | None, str]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT column_name, data_type, character_maximum_length, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name = 'protective_orders' "
                        "AND column_name IN ('trigger_quote_source', 'trigger_quote_ts')"
                    )
                )
            ).all()
            return {row[0]: (row[1], row[2], row[3]) for row in rows}
    finally:
        await engine.dispose()


async def _has_check(url: str) -> bool:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            value = (
                await conn.execute(
                    text(
                        "SELECT 1 FROM pg_constraint "
                        "WHERE conrelid = 'protective_orders'::regclass "
                        "AND contype = 'c' AND conname LIKE '%trigger_quote_source%'"
                    )
                )
            ).scalar()
            return bool(value)
    finally:
        await engine.dispose()


async def _cleanup(url: str) -> None:
    await _execute(
        url,
        (
            "DELETE FROM protective_orders WHERE protective_id = :pid",
            {"pid": PROTECTIVE_ID},
        ),
        (
            "DELETE FROM trade_accounts WHERE user_id = :uid",
            {"uid": "ctp-d-migration"},
        ),
        ("DELETE FROM web_users WHERE username = :name", {"name": USERNAME}),
    )


async def _seed(url: str) -> None:
    """插入一条带 ``trigger_quote_source`` 的保护单（最小非空列）。"""
    await _cleanup(url)
    now = datetime(2026, 1, 5, 9, 0)
    await _execute(
        url,
        (
            """
            INSERT INTO web_users (username, password_hash, role, status, live_enabled, token_version, created_at)
            VALUES (:name, 'x', 'user', 'active', false, 0, :ts)
            """,
            {"name": USERNAME, "ts": now},
        ),
        (
            """
            INSERT INTO trade_accounts (
                owner_id, name, broker_id, environment, ctp_session_profile, user_id,
                encrypted_password, app_id, encrypted_auth_code, auth_required,
                md_front, trade_front, is_active, created_at, updated_at
            ) SELECT id, 'ctp-d-migration', '9999', 'LIVE', 'STANDARD', 'ctp-d-migration',
                     'x', 'simnow_client_test', '', true,
                     'tcp://a', 'tcp://a', false, :ts, :ts
            FROM web_users WHERE username = :name
            """,
            {"name": USERNAME, "ts": now},
        ),
        (
            """
            INSERT INTO protective_orders (
                protective_id, owner_id, account_id, contract, symbol, position_direction,
                kind, trigger_price, trigger_when, quantity, trailing_mode, status,
                created_by, trigger_quote_source, trigger_quote_ts, created_at, updated_at
            ) SELECT :pid, a.owner_id, a.id, 'rb2701', 'rb', 'LONG',
                     'STOP_LOSS', 3000, 'LTE', 1, 'NONE', 'TRIGGERED',
                     'trade_gateway', 'tq_fallback', :ts, :ts, :ts
            FROM trade_accounts a WHERE a.user_id = 'ctp-d-migration'
            """,
            {"pid": PROTECTIVE_ID, "ts": now},
        ),
    )


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    # 前序迁移测试可能把库停在任意历史版本：先回到 head 再降级到本迁移之前。
    _alembic("upgrade", "head", url=url)
    await _cleanup(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    _alembic("upgrade", "head", url=url)
    await _cleanup(url)
    try:
        yield url
    finally:
        await _cleanup(url)
        _alembic("upgrade", "head", url=url)


async def test_upgrade_adds_nullable_trigger_quote_columns(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _columns(url) == {}

    _alembic("upgrade", "head", url=url)
    columns = await _columns(url)
    assert columns["trigger_quote_source"][0] == "character varying"
    assert columns["trigger_quote_source"][1] == 16
    assert columns["trigger_quote_source"][2] == "YES"
    assert columns["trigger_quote_ts"][0] == "timestamp with time zone"
    assert columns["trigger_quote_ts"][2] == "YES"
    assert await _has_check(url) is True


async def test_downgrade_fails_closed_when_trigger_source_exists(
    alembic_env: str,
) -> None:
    """有 CTP/TQ 回退证据时拒绝降级，不静默丢审计列。"""
    url = alembic_env
    await _seed(url)
    assert await _scalar(
        url,
        "SELECT trigger_quote_source FROM protective_orders WHERE protective_id = :pid",
        {"pid": PROTECTIVE_ID},
    ) == "tq_fallback"

    proc = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert proc.returncode != 0
    assert "downgrade 拒绝" in proc.stderr + proc.stdout
    # 失败不改变版本/列，数据仍在。
    assert "trigger_quote_source" in await _columns(url)
    assert await _scalar(
        url,
        "SELECT count(*) FROM protective_orders WHERE protective_id = :pid",
        {"pid": PROTECTIVE_ID},
    ) == 1

    await _cleanup(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _columns(url) == {}
    assert await _has_check(url) is False

    _alembic("upgrade", NEW_REVISION, url=url)
    assert "trigger_quote_source" in await _columns(url)
    assert await _has_check(url) is True


async def test_trigger_quote_source_rejects_unknown_value(alembic_env: str) -> None:
    """值域 CHECK：只允许 ctp / tq_fallback / NULL。"""
    url = alembic_env
    await _seed(url)
    engine = create_async_engine(url)
    try:
        with pytest.raises(Exception, match="ck_protective_orders_trigger_quote_source"):
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE protective_orders SET trigger_quote_source = 'bogus' "
                        "WHERE protective_id = :pid"
                    ),
                    {"pid": PROTECTIVE_ID},
                )
    finally:
        await engine.dispose()
