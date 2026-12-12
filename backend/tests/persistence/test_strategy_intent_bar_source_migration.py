"""CTP-C 迁移：``strategy_order_intents.bar_source`` 加列/约束与降级纪律。

覆盖：upgrade 建 ``VARCHAR(16) NULL`` + 值域 CHECK；有数据时 downgrade
fail-closed（F-108 审计证据不得静默丢弃）；清空后 downgrade 删列、再次
upgrade 可重建。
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
PREVIOUS_REVISION = "f4a5b6c7d8e9"
NEW_REVISION = "a1b2c3d4e5f7"
INTENT_KEY = "ctp-c-migration-intent"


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


async def _scalar(url: str, sql: str, params: dict[str, Any] | None = None) -> Any:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql), params or {})).scalar()
    finally:
        await engine.dispose()


async def _column(url: str) -> tuple[str, int | None, str] | None:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT data_type, character_maximum_length, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name = 'strategy_order_intents' "
                        "AND column_name = 'bar_source'"
                    )
                )
            ).first()
            return (row[0], row[1], row[2]) if row else None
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
                        "WHERE conrelid = 'strategy_order_intents'::regclass "
                        "AND contype = 'c' AND conname LIKE '%bar_source%'"
                    )
                )
            ).scalar()
            return bool(value)
    finally:
        await engine.dispose()


async def _cleanup(url: str) -> None:
    await _execute(
        url,
        ("DELETE FROM strategy_order_intents WHERE intent_key = :key", {"key": INTENT_KEY}),
    )


async def _seed_intent(url: str) -> None:
    await _cleanup(url)
    now = datetime(2026, 1, 5, 9, 0)
    await _execute(
        url,
        (
            """
            INSERT INTO strategy_order_intents (
                intent_id, intent_key, instance_id, account_id, rule_id, symbol,
                contract, action, direction, quantity_mode, signal_bar_close_ts,
                signal_bar_close, signal_timeframe, execution_timeframe,
                execution_open_ts, status, bar_source, created_at, updated_at
            ) VALUES (
                :intent_id, :intent_key, 'si-ctp-c-migration', 7, 's1', 'rb',
                'rb2510', 'OPEN', 'LONG', 'RISK', :ts,
                3500, '15m', '1m', :ts, 'PENDING', 'tq_fallback', :ts, :ts
            )
            """,
            {
                "intent_id": f"intent-{INTENT_KEY}",
                "intent_key": INTENT_KEY,
                "ts": now,
            },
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


async def test_upgrade_adds_nullable_bar_source_and_check(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _column(url) is None

    _alembic("upgrade", "head", url=url)
    column = await _column(url)
    assert column is not None
    assert column[0] == "character varying"
    assert column[1] == 16
    assert column[2] == "YES"
    assert await _has_check(url) is True


async def test_downgrade_fails_closed_when_bar_source_exists(alembic_env: str) -> None:
    """有 CTP/TQ 回退证据时拒绝降级，不静默丢审计列。"""
    url = alembic_env
    await _seed_intent(url)
    assert (
        await _scalar(
            url,
            "SELECT bar_source FROM strategy_order_intents WHERE intent_key = :key",
            {"key": INTENT_KEY},
        )
        == "tq_fallback"
    )

    proc = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert proc.returncode != 0
    assert "downgrade 拒绝" in proc.stderr + proc.stdout
    # 失败不改变版本/列，数据仍在。
    assert await _column(url) is not None
    assert (
        await _scalar(
            url,
            "SELECT count(*) FROM strategy_order_intents WHERE intent_key = :key",
            {"key": INTENT_KEY},
        )
        == 1
    )

    await _cleanup(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _column(url) is None
    assert await _has_check(url) is False

    _alembic("upgrade", NEW_REVISION, url=url)
    assert await _column(url) is not None
    assert await _has_check(url) is True
