"""迁移：``strategy_state_events.severity`` 由 P0 收口为 CRITICAL。

覆盖：upgrade 把历史 ``P0`` 行改写为 ``CRITICAL`` 且旧值被 CHECK 拒绝；
downgrade 把 ``CRITICAL`` 映射回 ``P0`` 并恢复旧 CHECK；再次 upgrade 可重建。

复用 ``test_strategy_intent_bar_source_migration.py`` 的库连接辅助，避免
在迁移测试间重复定义同名 helper。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from tests.conftest import resolve_test_db_url
from tests.persistence.test_strategy_intent_bar_source_migration import (
    _alembic,
    _execute,
    _scalar,
)

pytestmark = pytest.mark.db

PREVIOUS_REVISION = "d7e8f9a0b1c2"
NEW_REVISION = "e8f9a0b1c2d4"
INSTANCE_ID = "si-state-severity-migration"


async def _insert_event(url: str, seq: int, severity: str) -> None:
    await _execute(
        url,
        (
            """
            INSERT INTO strategy_state_events (
                instance_id, seq, event_type, severity, payload
            ) VALUES (
                :instance_id, :seq, 'RISK_REJECTED', :severity, '{}'::jsonb
            )
            """,
            {"instance_id": INSTANCE_ID, "seq": seq, "severity": severity},
        ),
    )


async def _clear_state_events(url: str) -> None:
    await _execute(
        url,
        (
            "DELETE FROM strategy_state_events WHERE instance_id = :instance_id",
            {"instance_id": INSTANCE_ID},
        ),
    )


async def _severity_of(url: str, seq: int) -> Any:
    return await _scalar(
        url,
        "SELECT severity FROM strategy_state_events WHERE instance_id = :instance_id AND seq = :seq",
        {"instance_id": INSTANCE_ID, "seq": seq},
    )


@pytest_asyncio.fixture
async def state_severity_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    # 独立临时库已在 head；回到本迁移之前便于构造旧数据。
    _alembic("upgrade", "head", url=url)
    await _clear_state_events(url)
    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    try:
        yield url
    finally:
        await _clear_state_events(url)
        _alembic("upgrade", "head", url=url)


async def test_upgrade_converts_legacy_severity_to_critical(
    state_severity_env: str,
) -> None:
    url = state_severity_env
    await _insert_event(url, 1, "P0")
    assert await _severity_of(url, 1) == "P0"

    _alembic("upgrade", NEW_REVISION, url=url)
    assert await _severity_of(url, 1) == "CRITICAL"

    # 升级后 P0 被 CHECK 拒绝，CRITICAL 可正常写入。
    with pytest.raises(IntegrityError):
        await _insert_event(url, 2, "P0")
    await _insert_event(url, 2, "CRITICAL")
    assert (
        await _scalar(
            url,
            "SELECT count(*) FROM strategy_state_events WHERE instance_id = :instance_id AND severity = 'CRITICAL'",
            {"instance_id": INSTANCE_ID},
        )
        == 2
    )


async def test_downgrade_maps_critical_back_to_legacy_severity(
    state_severity_env: str,
) -> None:
    url = state_severity_env
    _alembic("upgrade", NEW_REVISION, url=url)
    await _insert_event(url, 1, "CRITICAL")

    _alembic("downgrade", PREVIOUS_REVISION, url=url)
    assert await _severity_of(url, 1) == "P0"

    # 回退后 CRITICAL 被旧 CHECK 拒绝，P0 可正常写入。
    with pytest.raises(IntegrityError):
        await _insert_event(url, 2, "CRITICAL")
    await _insert_event(url, 2, "P0")

    # 再次升级可重建新约束，历史旧值全量转 CRITICAL。
    _alembic("upgrade", NEW_REVISION, url=url)
    assert (
        await _scalar(
            url,
            "SELECT count(*) FROM strategy_state_events WHERE instance_id = :instance_id AND severity = 'CRITICAL'",
            {"instance_id": INSTANCE_ID},
        )
        == 2
    )
