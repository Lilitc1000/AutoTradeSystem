"""迁移验证：删除 ``uq_trades_legacy_trade_id`` 部分唯一索引。

覆盖：upgrade 后旧 NULL 账号索引不存在、``(account_id, trade_id)`` 唯一约束
仍保留；downgrade 按原定义重建、再次 upgrade 删除。不修改/删除任何历史账本行。
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import current_head, run_alembic

pytestmark = pytest.mark.db

PREVIOUS_REVISION = "e8f9a0b1c2d4"
LEGACY_INDEX = "uq_trades_legacy_trade_id"
ACCOUNT_TRADE_INDEX = "uq_trades_account_trade_id"


async def _trade_index_definitions(url: str) -> dict[str, str]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        """
                        SELECT indexname, indexdef
                        FROM pg_indexes
                        WHERE schemaname = 'public'
                          AND tablename = 'trades'
                          AND indexname IN (:legacy, :account_trade)
                        """
                    ),
                    {"legacy": LEGACY_INDEX, "account_trade": ACCOUNT_TRADE_INDEX},
                )
            ).all()
            return {row.indexname: row.indexdef for row in rows}
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def trades_index_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    run_alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        run_alembic("upgrade", "head", url=url)


async def test_upgrade_drops_legacy_index_and_keeps_account_unique(
    trades_index_env: str,
) -> None:
    indexes = await _trade_index_definitions(trades_index_env)
    assert LEGACY_INDEX not in indexes
    assert "UNIQUE INDEX" in indexes[ACCOUNT_TRADE_INDEX]
    assert "(account_id, trade_id)" in indexes[ACCOUNT_TRADE_INDEX]


async def test_downgrade_recreates_legacy_index_and_upgrade_drops_again(
    trades_index_env: str,
) -> None:
    url = trades_index_env
    run_alembic("downgrade", PREVIOUS_REVISION, url=url)
    downgraded = await _trade_index_definitions(url)
    assert "UNIQUE INDEX" in downgraded[LEGACY_INDEX]
    assert "WHERE ((trade_id IS NOT NULL) AND (account_id IS NULL))" in (
        downgraded[LEGACY_INDEX]
    )

    run_alembic("upgrade", current_head(), url=url)
    upgraded = await _trade_index_definitions(url)
    assert LEGACY_INDEX not in upgraded
    assert ACCOUNT_TRADE_INDEX in upgraded
