"""迁移验证：roll_plans 增加盘前/异常标记，trigger_source 允许 live_preopen。

在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test`` 库）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import alembic_proc as _alembic
from tests.persistence.alembic_helpers import fetch_all as _fetch_all

pytestmark = pytest.mark.db

PARENT_REVISION = "b0c1d2e3f4a5"
REVISION = "d9e0f1a2b3c4"


async def _abnormal_column_info(url: str) -> dict[str, Any]:
    rows = await _fetch_all(
        url,
        """
        SELECT column_name, is_nullable, character_maximum_length
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'roll_plans'
          AND column_name = 'abnormal_reason'
        """,
    )
    return {row.column_name: row for row in rows}


async def _trigger_constraint(url: str) -> str:
    rows = await _fetch_all(
        url,
        """
        SELECT pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE conname = 'ck_roll_plans_trigger_source' AND conrelid = 'roll_plans'::regclass
        """,
    )
    return str(rows[0].definition) if rows else ""


@pytest_asyncio.fixture
async def roll_abnormal_alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic("upgrade", "head", url=url)


async def test_upgrade_adds_nullable_abnormal_reason_and_live_preopen(roll_abnormal_alembic_env: str) -> None:
    columns = await _abnormal_column_info(roll_abnormal_alembic_env)
    assert set(columns) == {"abnormal_reason"}
    assert columns["abnormal_reason"].is_nullable == "YES"
    assert columns["abnormal_reason"].character_maximum_length == 64
    definition = await _trigger_constraint(roll_abnormal_alembic_env)
    assert "live_preopen" in definition
    assert "validated_event" in definition and "manual" in definition and "backtest" in definition


async def test_downgrade_removes_column_and_live_preopen_then_upgrades_again(roll_abnormal_alembic_env: str) -> None:
    url = roll_abnormal_alembic_env
    _alembic("downgrade", PARENT_REVISION, url=url)
    assert await _abnormal_column_info(url) == {}
    assert "live_preopen" not in await _trigger_constraint(url)
    _alembic("upgrade", REVISION, url=url)
    assert set(await _abnormal_column_info(url)) == {"abnormal_reason"}
    assert "live_preopen" in await _trigger_constraint(url)
