"""模板来源列移除迁移：删除列/索引、保留既有策略、降级重建空列。"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import (
    alembic_proc as _alembic,
)
from tests.persistence.alembic_helpers import (
    fetch_all as _fetch_all,
)
from tests.persistence.alembic_helpers import (
    fetch_scalar as _fetch_scalar,
)

pytestmark = pytest.mark.db

PREVIOUS_REVISION = "f0a1b2c3d4e5"
USERNAME = "drop-template-mig-user"
STRATEGY_ID = "stg-drop-template-mig"


@pytest_asyncio.fixture
async def drop_template_alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic("upgrade", "head", url=url)


async def _insert_user_and_strategy(url: str, *, with_template_key: bool) -> tuple[int, int]:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            user_id = int(
                (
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
                        {"username": USERNAME},
                    )
                ).scalar_one()
            )
            if with_template_key:
                strategy_pk = int(
                    (
                        await conn.execute(
                            text(
                                """
                                INSERT INTO strategies (
                                    strategy_id, name, owner_id, type, universe, code,
                                    params_schema, current_version, status, created_at,
                                    source_template_key
                                ) VALUES (
                                    :strategy_id, '默认趋势策略', :owner_id, 'USER',
                                    '["rb"]'::jsonb, 'code', '{}'::jsonb, 1, 'READY', now(),
                                    'DEFAULT_TREND_ATR'
                                ) RETURNING id
                                """
                            ),
                            {"strategy_id": STRATEGY_ID, "owner_id": user_id},
                        )
                    ).scalar_one()
                )
            else:
                strategy_pk = int(
                    (
                        await conn.execute(
                            text(
                                """
                                INSERT INTO strategies (
                                    strategy_id, name, owner_id, type, universe, code,
                                    params_schema, current_version, status, created_at
                                ) VALUES (
                                    :strategy_id, '默认趋势策略', :owner_id, 'USER',
                                    '["rb"]'::jsonb, 'code', '{}'::jsonb, 1, 'READY', now()
                                ) RETURNING id
                                """
                            ),
                            {"strategy_id": STRATEGY_ID, "owner_id": user_id},
                        )
                    ).scalar_one()
                )
            await conn.execute(
                text(
                    """
                    INSERT INTO strategy_versions (
                        strategy_pk, version, params, code, code_hash,
                        params_schema, changelog, kind, created_at
                    ) VALUES (
                        :strategy_pk, 1, '{}'::jsonb, 'code', 'hash',
                        '{}'::jsonb, '初始版本', 'LEGACY', now()
                    )
                    """
                ),
                {"strategy_pk": strategy_pk},
            )
        return user_id, strategy_pk
    finally:
        await engine.dispose()


async def test_head_has_no_template_column_or_index_but_keeps_seed_marker(
    drop_template_alembic_env: str,
) -> None:
    url = drop_template_alembic_env
    columns = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'strategies' AND column_name = 'source_template_key'
        """,
    )
    assert columns == []
    indexes = await _fetch_all(
        url,
        "SELECT indexname FROM pg_indexes WHERE tablename = 'strategies' AND indexname = :name",
        {"name": "uq_strategies_owner_template_key"},
    )
    assert indexes == []
    # default_strategy_seeded_at 是内部 seed 幂等标记，模板特性移除后保留。
    marker = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'web_users' AND column_name = 'default_strategy_seeded_at'
        """,
    )
    assert marker == [("default_strategy_seeded_at",)]


async def test_upgrade_drops_column_and_index_but_keeps_existing_strategy(
    drop_template_alembic_env: str,
) -> None:
    url = drop_template_alembic_env
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    user_id, strategy_pk = await _insert_user_and_strategy(url, with_template_key=True)

    _alembic("upgrade", "head", url=url)

    columns = await _fetch_all(
        url,
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'strategies' AND column_name = 'source_template_key'
        """,
    )
    assert columns == []
    indexes = await _fetch_all(
        url,
        "SELECT indexname FROM pg_indexes WHERE tablename = 'strategies' AND indexname = :name",
        {"name": "uq_strategies_owner_template_key"},
    )
    assert indexes == []
    # 既有默认策略保留为普通策略：不删行、不改名称、不改版本。
    rows = await _fetch_all(
        url,
        "SELECT id, strategy_id, name, owner_id FROM strategies WHERE strategy_id = :strategy_id",
        {"strategy_id": STRATEGY_ID},
    )
    assert rows == [(strategy_pk, STRATEGY_ID, "默认趋势策略", user_id)]
    versions = await _fetch_scalar(
        url,
        "SELECT count(*) FROM strategy_versions WHERE strategy_pk = :strategy_pk",
        {"strategy_pk": strategy_pk},
    )
    assert versions == 1


async def test_downgrade_restores_empty_column_and_partial_unique_index(
    drop_template_alembic_env: str,
) -> None:
    url = drop_template_alembic_env
    # 在 head 形状下先写入一条普通策略，确认 downgrade 不删除它。
    user_id, strategy_pk = await _insert_user_and_strategy(url, with_template_key=False)

    _alembic("downgrade", PREVIOUS_REVISION, url=url)

    columns = await _fetch_all(
        url,
        """
        SELECT column_name, is_nullable FROM information_schema.columns
        WHERE table_name = 'strategies' AND column_name = 'source_template_key'
        """,
    )
    assert columns == [("source_template_key", "YES")]
    index_rows = await _fetch_all(
        url,
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'strategies' AND indexname = :name",
        {"name": "uq_strategies_owner_template_key"},
    )
    assert len(index_rows) == 1
    indexdef = str(index_rows[0][0])
    assert "UNIQUE INDEX" in indexdef
    assert "source_template_key IS NOT NULL" in indexdef
    row = await _fetch_all(
        url,
        "SELECT owner_id, source_template_key FROM strategies WHERE strategy_id = :strategy_id",
        {"strategy_id": STRATEGY_ID},
    )
    assert row == [(user_id, None)]

    _alembic("upgrade", "head", url=url)
    rows = await _fetch_all(
        url,
        "SELECT count(*) FROM strategies WHERE strategy_id = :strategy_id",
        {"strategy_id": STRATEGY_ID},
    )
    assert rows == [(1,)]
    assert (
        await _fetch_scalar(
            url,
            "SELECT count(*) FROM strategy_versions WHERE strategy_pk = :strategy_pk",
            {"strategy_pk": strategy_pk},
        )
        == 1
    )
