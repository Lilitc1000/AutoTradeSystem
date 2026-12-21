"""B-02 P2 迁移：``strategy_order_intents`` resting LIMIT 字段/约束/降级纪律。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.persistence.migration_support import (
    alembic_proc as _alembic,
)
from tests.persistence.migration_support import (
    execute_statements as _execute,
)
from tests.persistence.migration_support import (
    fetch_scalar as _scalar,
)
from tests.persistence.migration_support import resolve_test_db_url

pytestmark = pytest.mark.db

PREVIOUS_REVISION = "a0b1c2d3e4f5"
NEW_REVISION = "b1c2d3e4f5a6"
INSTANCE_ID = "si-p2-resting-migration"
INTENT_KEY = "p2-resting-migration-intent"
CLIENT_ID = "p2-resting-client"

_RESTING_COLUMNS = {
    "order_kind",
    "limit_price",
    "ttl_bars",
    "ttl_remaining",
    "client_order_id",
    "cancel_requested_at",
}


async def _resting_columns(url: str) -> dict[str, tuple[str, int | None, str, str | None]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT column_name, data_type, character_maximum_length, is_nullable, column_default "
                        "FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'strategy_order_intents' "
                        "AND column_name = ANY(:names)"
                    ),
                    {"names": sorted(_RESTING_COLUMNS)},
                )
            ).all()
            return {row[0]: (row[1], row[2], row[3], row[4]) for row in rows}
    finally:
        await engine.dispose()


async def _cleanup_resting(url: str) -> None:
    await _execute(
        url,
        (
            "DELETE FROM strategy_order_intents WHERE instance_id = :instance",
            {"instance": INSTANCE_ID},
        ),
    )


async def _seed_resting(url: str, *, intent_key: str = INTENT_KEY) -> None:
    await _execute(
        url,
        (
            """
            INSERT INTO strategy_order_intents (
                intent_id, intent_key, instance_id, account_id, rule_id, symbol, contract,
                action, direction, quantity_mode, requested_lots, order_kind,
                limit_price, ttl_bars, ttl_remaining, client_order_id,
                signal_bar_close_ts, signal_bar_close, signal_timeframe,
                execution_timeframe, execution_open_ts, status, bar_source,
                created_at, updated_at
            ) VALUES (
                :intent_id, :intent_key, :instance, 7, 's1', 'rb', 'rb2601',
                'OPEN', 'LONG', 'FIXED', 1, 'RESTING_LIMIT',
                3490, 2, 2, :client_id,
                :ts, 3500, '15m',
                '1m', :ts, 'PENDING', 'tq',
                :ts, :ts
            )
            """,
            {
                "intent_id": f"intent-{intent_key}",
                "intent_key": intent_key,
                "instance": INSTANCE_ID,
                "client_id": CLIENT_ID if intent_key == INTENT_KEY else f"{CLIENT_ID}-2",
                "ts": datetime(2026, 1, 5, 9, 0),
            },
        ),
    )


@pytest_asyncio.fixture
async def resting_alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    await _cleanup_resting(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    _alembic("upgrade", "head", url=url)
    await _cleanup_resting(url)
    try:
        yield url
    finally:
        await _cleanup_resting(url)
        _alembic("upgrade", "head", url=url)


async def test_upgrade_adds_resting_columns_and_defaults(resting_alembic_env: str) -> None:
    url = resting_alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _resting_columns(url) == {}

    _alembic("upgrade", "head", url=url)
    columns = await _resting_columns(url)
    assert set(columns) == _RESTING_COLUMNS
    assert columns["order_kind"][0] == "character varying"
    assert columns["order_kind"][2] == "NO"
    assert "NEXT_OPEN" in str(columns["order_kind"][3])
    assert columns["limit_price"][0] == "numeric"
    assert columns["ttl_bars"][0] == "integer"
    assert columns["ttl_remaining"][0] == "integer"
    assert columns["client_order_id"][0] == "character varying"
    assert columns["client_order_id"][1] == 32
    assert columns["cancel_requested_at"][0] == "timestamp with time zone"


async def test_resting_row_is_written_and_client_id_is_unique(resting_alembic_env: str) -> None:
    url = resting_alembic_env
    await _seed_resting(url)
    assert (
        await _scalar(
            url,
            "SELECT order_kind || ':' || client_order_id || ':' || ttl_remaining::text "
            "FROM strategy_order_intents WHERE intent_key = :key",
            {"key": INTENT_KEY},
        )
        == "RESTING_LIMIT:p2-resting-client:2"
    )

    # 同 instance 的 client_order_id 部分唯一索引兜底，即使 intent_key 不同也不得重复。
    with pytest.raises(IntegrityError):
        await _seed_resting(url, intent_key="p2-resting-migration-intent-2")


async def test_resting_check_requires_limit_ttl_and_client_id(resting_alembic_env: str) -> None:
    url = resting_alembic_env
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            (
                """
                INSERT INTO strategy_order_intents (
                    intent_id, intent_key, instance_id, account_id, rule_id, symbol, contract,
                    action, direction, quantity_mode, requested_lots, order_kind,
                    limit_price, ttl_bars, ttl_remaining, client_order_id,
                    signal_bar_close_ts, signal_bar_close, signal_timeframe,
                    execution_timeframe, execution_open_ts, status, created_at, updated_at
                ) VALUES (
                    'intent-p2-invalid', 'p2-resting-invalid', :instance, 7, 's1', 'rb', 'rb2601',
                    'OPEN', 'LONG', 'FIXED', 1, 'RESTING_LIMIT',
                    3490, NULL, NULL, 'p2-invalid-client',
                    :ts, 3500, '15m', '1m', :ts, 'PENDING', :ts, :ts
                )
                """,
                {"instance": INSTANCE_ID, "ts": datetime(2026, 1, 5, 9, 0)},
            ),
        )


async def test_downgrade_fails_closed_when_resting_data_exists(resting_alembic_env: str) -> None:
    url = resting_alembic_env
    await _seed_resting(url)

    proc = _alembic("downgrade", PREVIOUS_REVISION, url=url, check=False)
    assert proc.returncode != 0
    assert "downgrade 拒绝" in proc.stderr + proc.stdout
    assert set(await _resting_columns(url)) == _RESTING_COLUMNS

    await _cleanup_resting(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _resting_columns(url) == {}
    _alembic("upgrade", NEW_REVISION, url=url)
    assert set(await _resting_columns(url)) == _RESTING_COLUMNS
