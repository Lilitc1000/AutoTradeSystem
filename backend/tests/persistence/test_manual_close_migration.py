"""F-10 迁移验证：manual_close_tasks / legs / attempts（F10-A + F10-B）。

覆盖当前 head（含 F80-D 账号窗口 migration）：

1. ``upgrade head`` 后三表、活跃任务部分唯一索引、attempt 未决唯一索引、
   ``requested_offset`` 新列与约束存在；
2. ``client_request_id`` 唯一、活跃任务互斥、legs/attempts 状态约束生效；
3. 同一 leg 只允许一个未决 attempt（PUBLISHING/SUBMITTED/UNKNOWN）；
4. 删除任务级联删除 legs/attempts；
5. ``downgrade`` 两段：head → f10a（删新列/未决索引，表仍在）→ c1d
   （删三表），再 ``upgrade head`` 可重建。

所有用例只在 ``_test`` 库执行（``resolve_test_db_url`` 拒绝非测试库），
不触碰 dev/生产库。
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
_REVISION = "b7d2e3f4a5b6"
_PREVIOUS_REVISION = "f10a2b3c4d5e"
_BASE_REVISION = "c1d2e3f4a5b6"
_UNRESOLVED_INDEX = "uq_manual_close_attempts_leg_unresolved"
_TABLES = ("manual_close_tasks", "manual_close_legs", "manual_close_attempts")
_TEST_USER = "f10a-migration-user"

_INSERT_TASK = """
INSERT INTO manual_close_tasks (
    task_id, client_request_id, account_id, owner_id, actor, contract, symbol,
    close_direction, position_direction, requested_quantity, price_type,
    status, plan_state, total_planned
) VALUES (
    :task_id, :client_request_id, :account_id, NULL, 'f10a-migration', 'rb2701', 'rb',
    'SHORT', 'LONG', :requested_quantity, 'MARKET',
    :status, 'PLANNED', 0
) RETURNING id
"""

_INSERT_LEG = """
INSERT INTO manual_close_legs (
    task_id, leg_no, "offset", planned_quantity
) VALUES (:task_id, 1, 'CLOSE', :planned_quantity) RETURNING id
"""

_INSERT_ATTEMPT = """
INSERT INTO manual_close_attempts (
    task_id, leg_id, attempt_no, idempotency_key, signal_id, round_id,
    status, requested_quantity
) VALUES (
    :task_id, :leg_id, :attempt_no, :idempotency_key, 'f10-abc-L1', :round_id,
    :status, :requested_quantity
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


async def _insert_task(
    url: str,
    *,
    task_id: str,
    client_request_id: str | None = None,
    account_id: int | None = None,
    status: str = "PENDING",
    requested_quantity: str = "3",
) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(
                text(_INSERT_TASK),
                {
                    "task_id": task_id,
                    "client_request_id": client_request_id,
                    "account_id": account_id,
                    "status": status,
                    "requested_quantity": requested_quantity,
                },
            )
            return int(result.scalar_one())
    finally:
        await engine.dispose()


async def _insert_leg(url: str, *, task_pk: int, planned_quantity: str = "3") -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(
                text(_INSERT_LEG),
                {"task_id": task_pk, "planned_quantity": planned_quantity},
            )
            return int(result.scalar_one())
    finally:
        await engine.dispose()


async def _insert_account(url: str) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(
                text(
                    """
                    INSERT INTO trade_accounts (
                        name, broker_id, user_id, encrypted_password, app_id,
                        encrypted_auth_code, md_front, trade_front, is_active,
                        created_at, updated_at
                    ) VALUES (
                        'f10a-migration-account', '9999', :user_id, 'x', '',
                        '', 'tcp://a', 'tcp://a', false, now(), now()
                    ) RETURNING id
                    """
                ),
                {"user_id": _TEST_USER},
            )
            return int(result.scalar_one())
    finally:
        await engine.dispose()


async def _table_exists(url: str, table: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
    return rows[0][0] is not None


async def _column_exists(url: str, table: str, column: str) -> bool:
    rows = await _fetch_all(
        url,
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = :table AND column_name = :column",
        {"table": table, "column": column},
    )
    return bool(rows)


async def _index_definition(url: str, table: str, index: str) -> str | None:
    rows = await _fetch_all(
        url,
        "SELECT indexdef FROM pg_indexes WHERE tablename = :table AND indexname = :index",
        {"table": table, "index": index},
    )
    return str(rows[0][0]) if rows else None


async def _insert_attempt(
    url: str,
    *,
    task_pk: int,
    leg_pk: int,
    attempt_no: int,
    idempotency_key: str,
    status: str = "PUBLISHING",
    requested_quantity: str = "2",
) -> None:
    await _execute(
        url,
        _INSERT_ATTEMPT,
        {
            "task_id": task_pk,
            "leg_id": leg_pk,
            "attempt_no": attempt_no,
            "idempotency_key": idempotency_key,
            "round_id": f"a{attempt_no}",
            "status": status,
            "requested_quantity": requested_quantity,
        },
    )


async def _current_revision(url: str) -> str | None:
    if not await _table_exists(url, "alembic_version"):
        return None
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def _ensure_head(url: str) -> None:
    """把测试库对齐到 head。

    ``db`` fixture 的 ``Base.metadata.create_all`` 会先建出本迁移的新表（含
    F10-B 新列/索引），但不推进 ``alembic_version``；若直接 ``upgrade head``
    会 DuplicateTable。测试库专用处理：

    - 已在 head 且三表齐全：只跑 ``upgrade head``（no-op）；
    - 三表不齐（后续 migration 可能已推进 alembic head，例如 F80-D）：
      从当前版本回退到 c1d 再重建，避免只 drop 表后 ``upgrade head`` no-op；
    - 版本停在 head/f10a：先 ``downgrade`` 到 c1d，让 alembic 自己删列/表。
    """
    current = await _current_revision(url)
    existing = [table for table in _TABLES if await _table_exists(url, table)]
    if len(existing) == len(_TABLES):
        _alembic("upgrade", "head", url=url)
        return
    if current is not None:
        # 从当前 revision 回退到 c1d；后续 migration（包括 F80-D）会随
        # upgrade head 重新应用。仅测试库会走到这里。
        _alembic("downgrade", _BASE_REVISION, url=url)
    else:
        for table in ("manual_close_attempts", "manual_close_legs", "manual_close_tasks"):
            if await _table_exists(url, table):
                await _execute(url, f'DROP TABLE "{table}" CASCADE')
    _alembic("upgrade", "head", url=url)


async def _cleanup(url: str) -> None:
    for table in _TABLES:
        if await _table_exists(url, table):
            await _execute(url, f'DELETE FROM "{table}"')
    await _execute(url, "DELETE FROM trade_accounts WHERE user_id = :user_id", {"user_id": _TEST_USER})


@pytest_asyncio.fixture
async def migration_url() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    await _ensure_head(url)
    await _cleanup(url)
    try:
        yield url
    finally:
        await _ensure_head(url)
        await _cleanup(url)


async def test_upgrade_creates_tables_constraints_and_partial_index(
    migration_url: str,
) -> None:
    url = migration_url
    for table in _TABLES:
        assert await _table_exists(url, table) is True

    indexes = await _fetch_all(
        url,
        "SELECT indexname, indexdef FROM pg_indexes "
        "WHERE tablename = 'manual_close_tasks' ORDER BY indexname",
    )
    by_name = {row[0]: row[1] for row in indexes}
    active = by_name["uq_manual_close_tasks_active"]
    assert "UNIQUE" in active
    assert "WHERE" in active
    for status in ("PENDING", "RUNNING", "RETRY_WAIT"):
        assert status in active
    assert "uq_manual_close_tasks_active" in by_name
    assert "ix_manual_close_tasks_status_next_retry" in by_name
    assert "ix_manual_close_tasks_account_created" in by_name

    constraints = await _fetch_all(
        url,
        "SELECT conname FROM pg_constraint WHERE conrelid = 'manual_close_tasks'::regclass",
    )
    names = {row[0] for row in constraints}
    assert "ck_manual_close_tasks_requested" in names
    assert "ck_manual_close_tasks_planned" in names
    assert "ck_manual_close_tasks_filled" in names

    # F10-B：用户原始 offset 必须持久化（快照不可用时按显式桶规划）。
    assert await _column_exists(url, "manual_close_tasks", "requested_offset") is True
    columns = await _fetch_all(
        url,
        "SELECT is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name = 'manual_close_tasks' AND column_name = 'requested_offset'",
    )
    assert columns[0][0] == "NO"
    assert "CLOSE" in str(columns[0][1])

    # F10-B：同一 leg 最多一个未决 attempt 的部分唯一索引。
    unresolved = await _index_definition(
        url, "manual_close_attempts", _UNRESOLVED_INDEX
    )
    assert unresolved is not None
    assert "UNIQUE" in unresolved
    assert "WHERE" in unresolved
    for status in ("PUBLISHING", "SUBMITTED", "UNKNOWN"):
        assert status in unresolved


async def test_client_request_id_unique_and_active_task_exclusive(
    migration_url: str,
) -> None:
    url = migration_url
    account_id = await _insert_account(url)
    await _insert_task(
        url, task_id="f10a-task-1", client_request_id="f10a-req-1", account_id=account_id
    )

    with pytest.raises(IntegrityError):
        await _insert_task(
            url, task_id="f10a-task-2", client_request_id="f10a-req-1", account_id=account_id
        )

    with pytest.raises(IntegrityError):
        await _insert_task(url, task_id="f10a-task-3", account_id=account_id)

    # 终态任务不参与活跃互斥，可再建一个新活跃任务。
    await _execute(
        url,
        "UPDATE manual_close_tasks SET status = 'COMPLETED' WHERE task_id = 'f10a-task-1'",
    )
    await _insert_task(url, task_id="f10a-task-4", account_id=account_id)
    rows = await _fetch_all(
        url,
        "SELECT task_id, status, requested_offset FROM manual_close_tasks ORDER BY task_id",
    )
    assert [tuple(row) for row in rows] == [
        ("f10a-task-1", "COMPLETED", "CLOSE"),
        ("f10a-task-4", "PENDING", "CLOSE"),
    ]


async def test_leg_and_attempt_constraints_and_cascade(
    migration_url: str,
) -> None:
    url = migration_url
    account_id = await _insert_account(url)
    task_pk = await _insert_task(url, task_id="f10a-cascade", account_id=account_id)
    leg_pk = await _insert_leg(url, task_pk=task_pk, planned_quantity="2")
    await _insert_attempt(
        url,
        task_pk=task_pk,
        leg_pk=leg_pk,
        attempt_no=1,
        idempotency_key="f10a-idem-1",
    )

    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "UPDATE manual_close_legs SET filled_quantity = 3 WHERE id = :leg_id",
            {"leg_id": leg_pk},
        )
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "UPDATE manual_close_tasks SET total_filled = 1, total_planned = 0 "
            "WHERE id = :task_pk",
            {"task_pk": task_pk},
        )

    await _execute(url, "DELETE FROM manual_close_tasks WHERE id = :task_pk", {"task_pk": task_pk})
    assert (await _fetch_all(url, "SELECT count(*) FROM manual_close_legs"))[0][0] == 0
    assert (await _fetch_all(url, "SELECT count(*) FROM manual_close_attempts"))[0][0] == 0


async def test_unresolved_attempt_index_blocks_second_inflight(
    migration_url: str,
) -> None:
    """INV-F10-05：同一 leg 同时只允许一个未决 attempt（PARTIAL 不互斥）。"""
    url = migration_url
    account_id = await _insert_account(url)
    task_pk = await _insert_task(url, task_id="f10b-unresolved", account_id=account_id)
    leg_pk = await _insert_leg(url, task_pk=task_pk, planned_quantity="2")

    await _insert_attempt(
        url,
        task_pk=task_pk,
        leg_pk=leg_pk,
        attempt_no=1,
        idempotency_key="f10b-unresolved-1",
        status="PUBLISHING",
    )
    with pytest.raises(IntegrityError):
        await _insert_attempt(
            url,
            task_pk=task_pk,
            leg_pk=leg_pk,
            attempt_no=2,
            idempotency_key="f10b-unresolved-2",
            status="SUBMITTED",
        )

    # 已解析的 PARTIAL 不再算未决，可以为剩余量创建下一 attempt。
    await _execute(
        url,
        "UPDATE manual_close_attempts SET status = 'PARTIAL' "
        "WHERE idempotency_key = 'f10b-unresolved-1'",
    )
    await _insert_attempt(
        url,
        task_pk=task_pk,
        leg_pk=leg_pk,
        attempt_no=2,
        idempotency_key="f10b-unresolved-2",
        status="SUBMITTED",
    )
    # UNKNOWN 仍是未决，禁止第三个。
    with pytest.raises(IntegrityError):
        await _insert_attempt(
            url,
            task_pk=task_pk,
            leg_pk=leg_pk,
            attempt_no=3,
            idempotency_key="f10b-unresolved-3",
            status="UNKNOWN",
        )


async def test_downgrade_two_steps_drops_runner_columns_then_tables(
    migration_url: str,
) -> None:
    """head → f10a 只删新列/未决索引；再 → c1d 删三表；upgrade head 恢复。"""
    url = migration_url
    assert await _column_exists(url, "manual_close_tasks", "requested_offset") is True
    assert (
        await _index_definition(url, "manual_close_attempts", _UNRESOLVED_INDEX)
        is not None
    )

    _alembic("downgrade", _PREVIOUS_REVISION, url=url)
    for table in _TABLES:
        assert await _table_exists(url, table) is True
    assert await _column_exists(url, "manual_close_tasks", "requested_offset") is False
    assert (
        await _index_definition(url, "manual_close_attempts", _UNRESOLVED_INDEX)
        is None
    )

    _alembic("downgrade", _BASE_REVISION, url=url)
    for table in _TABLES:
        assert await _table_exists(url, table) is False

    _alembic("upgrade", "head", url=url)
    for table in _TABLES:
        assert await _table_exists(url, table) is True
    assert await _column_exists(url, "manual_close_tasks", "requested_offset") is True
    assert (
        await _index_definition(url, "manual_close_attempts", _UNRESOLVED_INDEX)
        is not None
    )
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    current = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert current[0][0] in ScriptDirectory.from_config(config).get_heads()
