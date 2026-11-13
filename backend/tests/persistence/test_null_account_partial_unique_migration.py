"""P2-10 迁移验证：NULL account_id 部分唯一索引 upgrade/downgrade。

在真实测试库上执行 alembic（resolve_test_db_url 负责拒绝非 _test 库）。
只验证索引与重复 NULL 行的 fail-closed；不修改正式库、不删除历史账本行。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
BASE_REVISION = "b9c0d1e2f3a4"
REVISION = "d2e3f4a5b6c7"
DAILY_INDEX = "uq_daily_pnl_instance_date_null_account"
SETTLEMENT_INDEX = "uq_settlements_date_source_null_account"
TEST_INSTANCE = "p210-null-instance"
TEST_SOURCE = "p210-null-source"
TEST_DATE = datetime(2026, 1, 2, tzinfo=UTC)

_INSERT_DAILY = """
INSERT INTO daily_pnl (
    account_id, instance_id, date, realized, unrealized, equity, created_at
) VALUES (NULL, :instance_id, CAST(:date AS timestamptz), 0, 0, 100, now())
"""

_INSERT_SETTLEMENT = """
INSERT INTO settlements (
    account_id, date, source, diff_summary, imported_at
) VALUES (NULL, CAST(:date AS timestamptz), :source, '{}'::jsonb, now())
"""


def _alembic(*args: str, url: str) -> None:
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n"
        f"{proc.stderr}\n{proc.stdout}"
    )


def _alembic_failure(*args: str, url: str) -> str:
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, f"alembic {' '.join(args)} 本应失败但成功：{proc.stdout}"
    return f"{proc.stderr}\n{proc.stdout}"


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


async def _cleanup(url: str) -> None:
    await _execute(
        url,
        (
            "DELETE FROM daily_pnl WHERE instance_id = :instance_id",
            {"instance_id": TEST_INSTANCE},
        ),
        (
            "DELETE FROM settlements WHERE source = :source",
            {"source": TEST_SOURCE},
        ),
        (
            "DELETE FROM audit_log WHERE action IN "
            "('migration.null_account_partial_unique', "
            "'migration.null_account_partial_unique_downgrade')",
            {},
        ),
    )


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    await _cleanup(url)
    try:
        yield url
    finally:
        await _cleanup(url)
        _alembic("upgrade", "head", url=url)


async def _index_definitions(url: str) -> dict[str, str]:
    rows = await _fetch_all(
        url,
        """
        SELECT indexname, indexdef
        FROM pg_indexes
        WHERE schemaname = 'public'
          AND indexname IN (:daily_index, :settlement_index)
        """,
        {"daily_index": DAILY_INDEX, "settlement_index": SETTLEMENT_INDEX},
    )
    return {row.indexname: row.indexdef for row in rows}


async def test_upgrade_creates_partial_unique_indexes(alembic_env: str) -> None:
    url = alembic_env
    indexes = await _index_definitions(url)
    assert set(indexes) == {DAILY_INDEX, SETTLEMENT_INDEX}
    for definition in indexes.values():
        assert "UNIQUE INDEX" in definition
        assert "WHERE (account_id IS NULL)" in definition


async def test_null_rows_cannot_duplicate_after_upgrade(alembic_env: str) -> None:
    url = alembic_env
    await _execute(
        url,
        (
            _INSERT_DAILY,
            {"instance_id": TEST_INSTANCE, "date": TEST_DATE},
        ),
    )
    with pytest.raises(Exception) as daily_error:
        await _execute(
            url,
            (
                _INSERT_DAILY,
                {"instance_id": TEST_INSTANCE, "date": TEST_DATE},
            ),
        )
    assert DAILY_INDEX in str(daily_error.value)

    await _execute(
        url,
        (
            _INSERT_SETTLEMENT,
            {"source": TEST_SOURCE, "date": TEST_DATE},
        ),
    )
    with pytest.raises(Exception) as settlement_error:
        await _execute(
            url,
            (
                _INSERT_SETTLEMENT,
                {"source": TEST_SOURCE, "date": TEST_DATE},
            ),
        )
    assert SETTLEMENT_INDEX in str(settlement_error.value)


async def test_upgrade_fails_closed_on_existing_duplicate_null_rows(
    alembic_env: str,
) -> None:
    """历史重复 NULL 行必须先人工处理，迁移绝不自动删除账本。"""
    url = alembic_env
    _alembic("downgrade", BASE_REVISION, url=url)
    await _cleanup(url)
    await _execute(
        url,
        (_INSERT_DAILY, {"instance_id": TEST_INSTANCE, "date": TEST_DATE}),
        (_INSERT_DAILY, {"instance_id": TEST_INSTANCE, "date": TEST_DATE}),
    )

    output = _alembic_failure("upgrade", REVISION, url=url)
    assert "P2-10 迁移中止" in output
    assert "daily_pnl" in output
    assert "不自动删除/合并" in output

    versions = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert versions[0].version_num == BASE_REVISION
    rows = await _fetch_all(
        url,
        "SELECT count(*) AS n FROM daily_pnl WHERE instance_id = :instance_id",
        {"instance_id": TEST_INSTANCE},
    )
    assert rows[0].n == 2  # fail-closed 未删除任何行

    await _cleanup(url)
    _alembic("upgrade", "head", url=url)


async def test_downgrade_drops_indexes_and_writes_audit(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", BASE_REVISION, url=url)

    indexes = await _index_definitions(url)
    assert indexes == {}

    audits = await _fetch_all(
        url,
        "SELECT detail FROM audit_log WHERE action = "
        "'migration.null_account_partial_unique_downgrade' ORDER BY id DESC LIMIT 1",
    )
    assert audits
    assert "no rows changed" in audits[0].detail["detail"]

    _alembic("upgrade", "head", url=url)
    indexes = await _index_definitions(url)
    assert set(indexes) == {DAILY_INDEX, SETTLEMENT_INDEX}
