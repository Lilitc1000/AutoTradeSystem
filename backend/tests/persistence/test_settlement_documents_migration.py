"""settlement_documents 迁移验证（Wave S2-A；WS2-01 / INV-S2-18）。

在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test`` 库）。
每条用例都先从父 revision 无条件重放本迁移（只 DROP ``settlement_documents``），
确保验证的是 migration DDL 而不是 ``Base.metadata.create_all`` 建出的表。
覆盖：

1. ``upgrade head`` 新增独立表：一对一唯一键、FK ON DELETE CASCADE、
   parse_status CHECK、raw_sha256 部分索引；
2. 旧结算行不回填、不生成 document 行（legacy_missing 由详情推导）；
3. 存在 ``raw_text`` 或 ``sections`` 时 ``downgrade`` fail-closed 拒绝；
4. 清空后可 downgrade 删表，再 upgrade head 可重建。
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
from tests.persistence.alembic_helpers import current_head

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
PARENT_REVISION = "e4f5a6b7c8d9"
TABLE = "settlement_documents"
TEST_DATE = datetime(2026, 1, 3, tzinfo=UTC)
RAW_SOURCE = "mig-doc-raw"
SECTION_SOURCE = "mig-doc-sections"

_INSERT_SETTLEMENT = """
INSERT INTO settlements (account_id, date, source, diff_summary, imported_at)
VALUES (NULL, CAST(:date AS timestamptz), :source, '{}'::jsonb, now())
RETURNING id
"""

_INSERT_DOCUMENT_RAW = """
INSERT INTO settlement_documents (
    settlement_id, raw_format, raw_text, raw_sha256, raw_bytes,
    sections, parse_status, parse_warnings
) VALUES (
    :settlement_id, 'ctp_text', 'raw settlement text', :sha, 20,
    CAST(:sections AS jsonb), 'parsed', '[]'::jsonb
)
"""

_INSERT_DOCUMENT_SECTIONS = """
INSERT INTO settlement_documents (
    settlement_id, sections, parse_status, parse_warnings
) VALUES (
    :settlement_id, CAST(:sections AS jsonb), 'snapshot_only', '[]'::jsonb
)
"""

_SECTIONS_JSON = '{"version": 1, "funds": {"status": "absent", "reason": null, "items": null}}'


def _alembic(*args: str, url: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        check=False,
    )


def _alembic_ok(*args: str, url: str) -> None:
    proc = _alembic(*args, url=url)
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）：\n"
        f"{proc.stderr}\n{proc.stdout}"
    )


async def _execute(url: str, sql: str, params: dict[str, Any] | None = None) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params or {})
    finally:
        await engine.dispose()


async def _fetch_all(
    url: str, sql: str, params: dict[str, Any] | None = None
) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def _insert_settlement(url: str, source: str) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            rows = list(
                (
                    await conn.execute(
                        text(_INSERT_SETTLEMENT),
                        {"date": TEST_DATE, "source": source},
                    )
                ).all()
            )
            return int(rows[0][0])
    finally:
        await engine.dispose()


async def _cleanup(url: str) -> None:
    await _execute(
        url,
        "DELETE FROM settlements WHERE source IN (:raw, :sections)",
        {"raw": RAW_SOURCE, "sections": SECTION_SOURCE},
    )


async def _table_exists(url: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass('public.settlement_documents')")
    return bool(rows and rows[0][0] is not None)


async def _columns(url: str) -> dict[str, tuple[str, str]]:
    rows = await _fetch_all(
        url,
        """
        SELECT column_name, is_nullable, data_type
        FROM information_schema.columns
        WHERE table_name = 'settlement_documents'
        """,
    )
    return {str(name): (str(nullable), str(kind)) for name, nullable, kind in rows}


async def _constraint(url: str, name: str) -> tuple[str, str | None] | None:
    rows = await _fetch_all(
        url,
        """
        SELECT contype, confdeltype
        FROM pg_constraint
        WHERE conrelid = 'settlement_documents'::regclass AND conname = :name
        """,
        {"name": name},
    )
    if not rows:
        return None

    def _text(value: Any) -> str | None:
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    return _text(rows[0][0]) or "", _text(rows[0][1])


async def _index_definition(url: str, name: str) -> str | None:
    rows = await _fetch_all(
        url,
        "SELECT indexdef FROM pg_indexes "
        "WHERE tablename = 'settlement_documents' AND indexname = :name",
        {"name": name},
    )
    return str(rows[0][0]) if rows else None


async def _version(url: str) -> str:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert len(rows) == 1
    return str(rows[0].version_num)


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    # 先对齐 head，保证父 revision 依赖的既有表存在、alembic_version 可读。
    _alembic_ok("upgrade", "head", url=url)
    # 无条件删表（仅 ``_test`` 库；resolve_test_db_url 已硬门禁），再从父
    # revision 重放本迁移：测试库常被 ``Base.metadata.create_all`` 建表或
    # alembic_version 已在 head，若只在“约束缺失”时删表，upgrade 会空转，
    # 用例实际上没验证迁移 DDL（ck/uq/索引）。这里只删 settlement_documents，
    # 不触碰其它测试表。
    await _execute(url, f"DROP TABLE IF EXISTS {TABLE}")
    _alembic_ok("stamp", PARENT_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic_ok("upgrade", "head", url=url)
        await _cleanup(url)


@pytest.mark.asyncio
async def test_upgrade_adds_table_and_keeps_legacy_row_without_document(
    alembic_env: str,
) -> None:
    url = alembic_env
    await _cleanup(url)
    assert await _table_exists(url)

    columns = await _columns(url)
    expected = {
        "id",
        "settlement_id",
        "raw_format",
        "raw_text",
        "raw_sha256",
        "raw_bytes",
        "sections",
        "sections_version",
        "parse_status",
        "parse_warnings",
        "parsed_at",
        "created_at",
        "updated_at",
    }
    assert expected <= set(columns)
    assert columns["raw_text"][0] == "YES"
    assert columns["sections"][0] == "YES"
    assert columns["sections_version"][0] == "NO"
    assert columns["parse_status"][0] == "NO"
    assert columns["parse_warnings"][0] == "NO"

    unique = await _constraint(url, "uq_settlement_documents_settlement_id")
    assert unique is not None and unique[0] == "u"
    fk = await _constraint(
        url, "fk_settlement_documents_settlement_id_settlements"
    )
    assert fk is not None and fk[0] == "f" and fk[1] == "c"
    check = await _constraint(url, "ck_settlement_documents_status")
    assert check is not None and check[0] == "c"
    index = await _index_definition(url, "ix_settlement_documents_sha")
    assert index is not None and "raw_sha256" in index and "WHERE" in index

    # 旧行不回填：结算行存在但没有 document 行。
    settlement_id = await _insert_settlement(url, RAW_SOURCE)
    rows = await _fetch_all(
        url,
        "SELECT count(*) FROM settlement_documents WHERE settlement_id = :id",
        {"id": settlement_id},
    )
    assert int(rows[0][0]) == 0


@pytest.mark.asyncio
async def test_downgrade_fails_closed_when_raw_text_present(
    alembic_env: str,
) -> None:
    url = alembic_env
    await _cleanup(url)
    await _execute(url, "DELETE FROM settlements")
    settlement_id = await _insert_settlement(url, RAW_SOURCE)
    await _execute(
        url,
        _INSERT_DOCUMENT_RAW,
        {
            "settlement_id": settlement_id,
            "sha": "a" * 64,
            "sections": _SECTIONS_JSON,
        },
    )

    proc = _alembic("downgrade", PARENT_REVISION, url=url)
    assert proc.returncode != 0
    assert "downgrade 拒绝" in f"{proc.stderr}\n{proc.stdout}"
    assert await _version(url) == current_head()
    assert await _table_exists(url)


@pytest.mark.asyncio
async def test_downgrade_fails_closed_when_sections_present(
    alembic_env: str,
) -> None:
    url = alembic_env
    await _cleanup(url)
    await _execute(url, "DELETE FROM settlements")
    settlement_id = await _insert_settlement(url, SECTION_SOURCE)
    await _execute(
        url,
        _INSERT_DOCUMENT_SECTIONS,
        {"settlement_id": settlement_id, "sections": _SECTIONS_JSON},
    )

    proc = _alembic("downgrade", PARENT_REVISION, url=url)
    assert proc.returncode != 0
    assert "downgrade 拒绝" in f"{proc.stderr}\n{proc.stdout}"
    assert await _version(url) == current_head()

    # 清空后可降级删表，再升级回 head。
    await _execute(url, "DELETE FROM settlements")
    _alembic_ok("downgrade", PARENT_REVISION, url=url)
    assert await _version(url) == PARENT_REVISION
    assert not await _table_exists(url)
    _alembic_ok("upgrade", "head", url=url)
    assert await _version(url) == current_head()
    assert await _table_exists(url)
