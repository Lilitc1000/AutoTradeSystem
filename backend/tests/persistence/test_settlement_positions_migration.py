"""结算单原始持仓留档迁移：b3c4d5e6f7a8（settlements.settlement_positions）。

在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test`` 库）。
验证：nullable JSONB 列可存留档；旧行不回填（NULL=source_missing）；
存在留档行时 downgrade fail-closed，不静默丢失结算单明细。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import (
    alembic_proc as _alembic,
)
from tests.persistence.alembic_helpers import current_head
from tests.persistence.alembic_helpers import (
    execute_statements as _execute,
)
from tests.persistence.alembic_helpers import (
    fetch_all as _fetch_all,
)
from tests.persistence.alembic_helpers import (
    run_alembic_failure as _alembic_failure,
)

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
PARENT_REVISION = "f9a0b1c2d3e4"
COLUMN = "settlement_positions"
LEGACY_SOURCE = "mig-pos-legacy"
SNAPSHOT_SOURCE = "mig-pos-snapshot"
TEST_DATE = datetime(2026, 1, 2, tzinfo=UTC)
_SNAPSHOT_JSON = '[{"contract": "rb2701", "direction": "LONG", "quantity": "2", "avg_price": "3044.5"}]'

_INSERT_LEGACY = """
INSERT INTO settlements (account_id, date, source, diff_summary, imported_at)
VALUES (NULL, CAST(:date AS timestamptz), :source, '{}'::jsonb, now())
"""


async def _cleanup(url: str) -> None:
    await _execute(
        url,
        (
            "DELETE FROM settlements WHERE source IN (:legacy, :snapshot)",
            {"legacy": LEGACY_SOURCE, "snapshot": SNAPSHOT_SOURCE},
        ),
    )


async def _column(url: str) -> Any:
    rows = await _fetch_all(
        url,
        """
        SELECT is_nullable, data_type
        FROM information_schema.columns
        WHERE table_name = 'settlements' AND column_name = :column
        """,
        {"column": COLUMN},
    )
    return rows[0] if rows else None


async def _version(url: str) -> str:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert len(rows) == 1
    return str(rows[0].version_num)


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic("upgrade", "head", url=url)
        await _cleanup(url)


@pytest.mark.asyncio
async def test_upgrade_adds_nullable_column_and_keeps_legacy_null(
    alembic_env: str,
) -> None:
    url = alembic_env
    await _cleanup(url)
    column = await _column(url)
    assert column is not None
    assert column.is_nullable == "YES"
    assert column.data_type == "jsonb"

    # 与旧导入等价的插入（不提供新列）→ NULL，明确为 source_missing。
    await _execute(
        url,
        (_INSERT_LEGACY, {"date": TEST_DATE, "source": LEGACY_SOURCE}),
    )
    rows = await _fetch_all(
        url,
        f"SELECT {COLUMN} FROM settlements WHERE source = :source",
        {"source": LEGACY_SOURCE},
    )
    assert rows[0][0] is None


@pytest.mark.asyncio
async def test_downgrade_fails_closed_when_positions_present(
    alembic_env: str,
) -> None:
    url = alembic_env
    await _cleanup(url)
    # 测试库：仅保留本用例数据，避免其他行影响 downgrade 门禁。
    await _execute(url, ("DELETE FROM settlements", {}))
    await _execute(
        url,
        (
            _INSERT_LEGACY,
            {"date": TEST_DATE, "source": SNAPSHOT_SOURCE},
        ),
        (
            f"UPDATE settlements SET {COLUMN} = '{_SNAPSHOT_JSON}'::jsonb WHERE source = :source",
            {"source": SNAPSHOT_SOURCE},
        ),
    )

    output = _alembic_failure("downgrade", PARENT_REVISION, url=url)
    assert "downgrade 拒绝" in output
    assert await _version(url) == current_head()
    assert await _column(url) is not None

    # 清空留档后降级才允许；再升级恢复 head，供后续测试使用。
    await _execute(url, ("DELETE FROM settlements", {}))
    _alembic("downgrade", PARENT_REVISION, url=url)
    assert await _version(url) == PARENT_REVISION
    assert await _column(url) is None
    _alembic("upgrade", "head", url=url)
    assert await _version(url) == current_head()
