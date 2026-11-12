"""C05 迁移验证：改单单飞租约表 order_amend_intents 的结构、互斥与回滚。

覆盖迁移 ``c0a1b2c3d4e5``：

1. ``upgrade head`` 后表、普通索引与部分唯一索引存在，索引谓词只含
   ``status = 'ACTIVE'``（非 ACTIVE 终态行不参与互斥）；
2. 同一 order_id 只能有一个 ACTIVE：第二个 ACTIVE 触发唯一约束冲突，
   ACTIVE + 非 ACTIVE 及多个非 ACTIVE 可共存；
3. ``downgrade`` 到 c0 之前删除表与全部索引，再 ``upgrade head`` 可重建。

所有用例只在 ``_test`` 库执行（``resolve_test_db_url`` 拒绝非测试库），
结束后恢复 head 并清理测试行；不触碰 dev 库。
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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]

_REVISION = "c1d2e3f4a5b6"
_PREVIOUS_REVISION = "b016a2b3c4d5"
_TABLE = "order_amend_intents"
_ACTIVE_INDEX = "uq_order_amend_intents_active"
_LOOKUP_INDEX = "ix_order_amend_intents_order_created"
_TEST_ORDER_ID = "c05-migration-order-990001"

_INSERT_INTENT = """
INSERT INTO order_amend_intents (
    order_id, account_id, actor, new_signal_id, status, expires_at
) VALUES (
    :order_id, NULL, 'c05-migration-test', :new_signal_id, :status,
    now() + interval '60 seconds'
)
"""


def _alembic(*args: str, url: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n{proc.stderr}\n{proc.stdout}"
    )


async def _execute(url: str, *statements: tuple[str, dict[str, Any]]) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for sql, params in statements:
                await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _fetch_all(url: str, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def _insert_intent(url: str, *, order_id: str, status: str, new_signal_id: str | None = None) -> None:
    await _execute(
        url,
        (
            _INSERT_INTENT,
            {
                "order_id": order_id,
                "status": status,
                "new_signal_id": new_signal_id,
            },
        ),
    )


async def _version(url: str) -> str:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert len(rows) == 1
    return str(rows[0].version_num)


async def _table_exists(url: str, table: str) -> bool:
    rows = await _fetch_all(
        url,
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = :table
        """,
        {"table": table},
    )
    return bool(rows)


async def _index_defs(url: str) -> dict[str, str]:
    rows = await _fetch_all(
        url,
        """
        SELECT indexname, indexdef
        FROM pg_indexes
        WHERE schemaname = 'public' AND tablename = :table
        """,
        {"table": _TABLE},
    )
    return {str(row.indexname): str(row.indexdef) for row in rows}


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        # 即使用例把库降到上一版本，也先恢复 head 再清行，避免污染后续测试。
        _alembic("upgrade", "head", url=url)
        await _execute(url, (f"DELETE FROM {_TABLE}", {}))


async def test_upgrade_head_creates_lease_table_and_active_partial_index(
    alembic_env: str,
) -> None:
    """表/索引齐备，唯一索引只在 ACTIVE 行上生效（谓词不含终态）。"""
    url = alembic_env
    # 后续迁移会继续叠加到本 revision 之上，不断言具体 head（只确认已升级）。
    assert await _version(url) is not None
    assert await _table_exists(url, _TABLE)

    columns = await _fetch_all(
        url,
        """
        SELECT column_name, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = :table
        """,
        {"table": _TABLE},
    )
    column_map = {str(row.column_name): row for row in columns}
    assert {"order_id", "status", "expires_at"} <= column_map.keys()
    assert column_map["order_id"].is_nullable == "NO"
    assert column_map["status"].is_nullable == "NO"
    assert column_map["expires_at"].is_nullable == "NO"
    # 未显式写 status 时默认 ACTIVE，保证 INSERT 即形成租约。
    assert "ACTIVE" in str(column_map["status"].column_default)

    indexes = await _index_defs(url)
    assert set(indexes) >= {_ACTIVE_INDEX, _LOOKUP_INDEX}

    active_def = indexes[_ACTIVE_INDEX]
    assert active_def.startswith("CREATE UNIQUE INDEX")
    assert "WHERE" in active_def
    # 只看 WHERE 谓词，确认仅 ACTIVE 参与唯一约束。
    predicate = active_def.split("WHERE", 1)[1]
    assert "ACTIVE" in predicate
    for terminal in ("EXPIRED", "REPLACED", "CANCELLED", "FAILED"):
        assert terminal not in predicate

    lookup_def = indexes[_LOOKUP_INDEX]
    assert lookup_def.startswith("CREATE INDEX")
    assert " WHERE " not in lookup_def


async def test_active_partial_unique_index_enforces_single_active_per_order(
    alembic_env: str,
) -> None:
    """同 order_id 两个 ACTIVE 冲突；ACTIVE + 非 ACTIVE、多个非 ACTIVE 共存。"""
    url = alembic_env
    await _insert_intent(url, order_id=_TEST_ORDER_ID, status="ACTIVE", new_signal_id="sig-c05-1")

    with pytest.raises(IntegrityError, match=_ACTIVE_INDEX):
        await _insert_intent(url, order_id=_TEST_ORDER_ID, status="ACTIVE", new_signal_id="sig-c05-2")

    # 终态行保留追溯，不与 ACTIVE 争锁；非 ACTIVE 之间也不互斥。
    await _insert_intent(url, order_id=_TEST_ORDER_ID, status="EXPIRED")
    await _insert_intent(url, order_id=_TEST_ORDER_ID, status="CANCELLED")

    rows = await _fetch_all(
        url,
        f"SELECT status FROM {_TABLE} WHERE order_id = :order_id ORDER BY id",
        {"order_id": _TEST_ORDER_ID},
    )
    assert [str(row.status) for row in rows] == ["ACTIVE", "EXPIRED", "CANCELLED"]

    # 互斥范围是 order_id：其他订单仍可持有自己的 ACTIVE 租约。
    await _insert_intent(url, order_id=f"{_TEST_ORDER_ID}-other", status="ACTIVE")


async def test_downgrade_to_previous_drops_table_and_upgrade_recreates(
    alembic_env: str,
) -> None:
    """downgrade 到 c0 之前删表/索引，upgrade head 重建且不保留运行期锁状态。"""
    url = alembic_env
    assert await _version(url) is not None
    await _insert_intent(url, order_id=_TEST_ORDER_ID, status="ACTIVE")

    # 后续迁移已叠加到 c0 之上，必须显式降级到 c0 的前一版本才能回滚本迁移。
    _alembic("downgrade", _PREVIOUS_REVISION, url=url)

    assert await _version(url) == _PREVIOUS_REVISION
    assert not await _table_exists(url, _TABLE)
    assert await _index_defs(url) == {}

    _alembic("upgrade", "head", url=url)

    assert await _version(url) != _PREVIOUS_REVISION
    assert await _table_exists(url, _TABLE)
    indexes = await _index_defs(url)
    assert _ACTIVE_INDEX in indexes
    assert _LOOKUP_INDEX in indexes

    # 租约表只存运行期锁状态，重建后应为空表。
    rows = await _fetch_all(url, f"SELECT count(*) AS total FROM {_TABLE}")
    assert rows[0].total == 0
