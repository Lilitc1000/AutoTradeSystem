"""RC-F1 迁移验证：roll_plans / roll_legs 与 ownership、保护单迁移列。

覆盖：

1. ``upgrade head`` 后两张新表、活跃计划部分唯一索引、腿唯一键与数量约束；
2. 同一 ``(account_id, symbol, old_contract, new_contract)`` 非终态唯一，
   终态后可再建；
3. ``roll_plans`` 删除级联删除 ``roll_legs``；
4. ``protective_orders`` / ``strategy_position_ownership`` 新列与默认值；
5. ``downgrade``：有账本数据时 fail-closed；清理后 ``downgrade -1`` 删除新增
   对象，再 ``upgrade head`` 可重建。

只在 ``_test`` 库执行（``resolve_test_db_url`` 拒绝非测试库）。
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
from tests.persistence.alembic_helpers import current_head

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
_REVISION = "c7d8e9f0a1b2"
_PREVIOUS_REVISION = "b3c4d5e6f7a8"
_TABLES = ("roll_plans", "roll_legs")
_TEST_USER = "rcf1-migration-user"

_INSERT_PLAN = """
INSERT INTO roll_plans (
    plan_id, owner_id, account_id, symbol, old_contract, new_contract,
    direction, trigger_source, status, ownership_kind, planned_qty
) VALUES (
    :plan_id, :owner_id, :account_id, 'rb', 'rb2701', 'rb2705',
    'LONG', 'validated_event', :status, 'STRATEGY', 5
) RETURNING id
"""

_INSERT_LEG = """
INSERT INTO roll_legs (
    plan_id, leg_group, leg_type, seq, contract, direction, quantity
) VALUES (:plan_pk, 'STRATEGY', 'CLOSE_OLD', :seq, 'rb2701', 'LONG', :quantity)
RETURNING id
"""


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
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n{proc.stderr}\n{proc.stdout}"
    )


async def _execute(url: str, sql: str, params: dict[str, Any] | None = None) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params or {})
    finally:
        await engine.dispose()


async def _fetch_all(url: str, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def _table_exists(url: str, table: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
    return rows[0][0] is not None


async def _column_exists(url: str, table: str, column: str) -> bool:
    rows = await _fetch_all(
        url,
        "SELECT 1 FROM information_schema.columns WHERE table_name = :table AND column_name = :column",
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


async def _current_revision(url: str) -> str | None:
    if not await _table_exists(url, "alembic_version"):
        return None
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def _drop_roll_objects(url: str) -> None:
    """删除本迁移新增对象（测试库专用，幂等）。"""
    await _execute(url, "DROP TABLE IF EXISTS roll_legs CASCADE")
    await _execute(url, "DROP TABLE IF EXISTS roll_plans CASCADE")
    await _execute(url, "DROP INDEX IF EXISTS ix_protective_orders_roll_plan_id")
    for column in ("roll_source_protective_id", "roll_plan_id"):
        await _execute(url, f"ALTER TABLE protective_orders DROP COLUMN IF EXISTS {column}")
    await _execute(url, "DROP INDEX IF EXISTS ix_strategy_position_ownership_rolling_plan_id")
    # 历史本地测试库可能残留旧索引名（RC-F1 复审前版本）；仅清理，不作为契约。
    await _execute(url, "DROP INDEX IF EXISTS ix_strategy_ownership_rolling_plan_id")
    await _execute(
        url,
        "ALTER TABLE strategy_position_ownership DROP CONSTRAINT IF EXISTS ck_strategy_ownership_closed_for_roll_qty",
    )
    for column in ("closed_for_roll_qty", "rolling_plan_id"):
        await _execute(
            url,
            f"ALTER TABLE strategy_position_ownership DROP COLUMN IF EXISTS {column}",
        )


async def _ensure_head(url: str) -> None:
    """把测试库对齐到 head（create_all 与 alembic 混用时的幂等处理）。"""
    current = await _current_revision(url)
    tables_ok = all([await _table_exists(url, table) for table in _TABLES])
    columns_ok = await _column_exists(url, "strategy_position_ownership", "rolling_plan_id") and await _column_exists(
        url, "protective_orders", "roll_plan_id"
    )
    ownership_index_ok = (
        await _index_definition(
            url,
            "strategy_position_ownership",
            "ix_strategy_position_ownership_rolling_plan_id",
        )
        is not None
    )
    if current == current_head() and tables_ok and columns_ok and ownership_index_ok:
        return

    await _drop_roll_objects(url)
    # RC-B1（a9b8c7d6e5f4）在本迁移之后新增 instrument_cost_profiles；
    # stamp 到上一 revision 后会重放 head，create_all 已建的表必须一并清理，
    # 否则新迁移 create_table 报 DuplicateTable。
    await _execute(url, "DROP TABLE IF EXISTS instrument_cost_profiles CASCADE")
    if await _table_exists(url, "trade_accounts"):
        # 测试库 schema 可能由 Base.metadata.create_all 建出：先对齐上一 revision，
        # 再只应用本迁移，避免 DuplicateTable/DuplicateColumn。
        _alembic_ok("stamp", _PREVIOUS_REVISION, url=url)
        _alembic_ok("upgrade", "head", url=url)
    else:
        _alembic_ok("upgrade", "head", url=url)


async def _insert_user_account(url: str) -> tuple[int, int]:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            user_id = int(
                (
                    await conn.execute(
                        text(
                            "INSERT INTO web_users "
                            "(username, password_hash, role, status, created_at) "
                            "VALUES (:username, 'x', 'admin', 'active', now()) RETURNING id"
                        ),
                        {"username": _TEST_USER},
                    )
                ).scalar_one()
            )
            account_id = int(
                (
                    await conn.execute(
                        text(
                            "INSERT INTO trade_accounts ("
                            "owner_id, name, broker_id, user_id, encrypted_password, "
                            "encrypted_auth_code, md_front, trade_front, is_active, "
                            "created_at, updated_at"
                            ") VALUES ("
                            ":owner_id, 'rcf1-migration', '9999', :user_id, 'x', '', "
                            "'tcp://a', 'tcp://a', false, now(), now()"
                            ") RETURNING id"
                        ),
                        {"owner_id": user_id, "user_id": str(user_id)},
                    )
                ).scalar_one()
            )
            return user_id, account_id
    finally:
        await engine.dispose()


async def _insert_plan(
    url: str,
    *,
    owner_id: int,
    account_id: int,
    plan_id: str,
    status: str = "WAITING_EXEC_BAR",
) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            return int(
                (
                    await conn.execute(
                        text(_INSERT_PLAN),
                        {
                            "plan_id": plan_id,
                            "owner_id": owner_id,
                            "account_id": account_id,
                            "status": status,
                        },
                    )
                ).scalar_one()
            )
    finally:
        await engine.dispose()


async def _insert_leg(url: str, *, plan_pk: int, seq: int = 1, quantity: str = "5") -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            return int(
                (
                    await conn.execute(
                        text(_INSERT_LEG),
                        {"plan_pk": plan_pk, "seq": seq, "quantity": quantity},
                    )
                ).scalar_one()
            )
    finally:
        await engine.dispose()


async def _cleanup(url: str) -> None:
    for table in ("roll_legs", "roll_plans"):
        if await _table_exists(url, table):
            await _execute(url, f'DELETE FROM "{table}"')
    if await _table_exists(url, "strategy_position_ownership"):
        await _execute(url, "UPDATE strategy_position_ownership SET rolling_plan_id = NULL")
    if await _table_exists(url, "trade_accounts"):
        await _execute(
            url,
            "DELETE FROM trade_accounts WHERE user_id IN (SELECT id::text FROM web_users WHERE username = :u)",
            {"u": _TEST_USER},
        )
    if await _table_exists(url, "web_users"):
        await _execute(url, "DELETE FROM web_users WHERE username = :u", {"u": _TEST_USER})


@pytest_asyncio.fixture
async def migration_url() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    await _ensure_head(url)
    await _cleanup(url)
    try:
        yield url
    finally:
        await _cleanup(url)
        await _ensure_head(url)


async def test_upgrade_creates_tables_columns_and_partial_index(
    migration_url: str,
) -> None:
    url = migration_url
    for table in _TABLES:
        assert await _table_exists(url, table) is True
    for table, column in (
        ("protective_orders", "roll_plan_id"),
        ("protective_orders", "roll_source_protective_id"),
        ("strategy_position_ownership", "rolling_plan_id"),
        ("strategy_position_ownership", "closed_for_roll_qty"),
    ):
        assert await _column_exists(url, table, column) is True

    index = await _index_definition(url, "roll_plans", "uq_roll_plans_active")
    assert index is not None
    assert "UNIQUE" in index
    assert "WHERE" in index
    for status in ("COMPLETED", "MANUAL_REQUIRED", "CANCELLED"):
        assert status in index

    columns = await _fetch_all(
        url,
        "SELECT is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name = 'strategy_position_ownership' "
        "AND column_name = 'closed_for_roll_qty'",
    )
    assert columns[0][0] == "NO"
    assert "0" in str(columns[0][1])

    # 索引名必须与 ORM ``index=True`` 自动名一致，避免 alembic autogenerate 漂移。
    ownership_index = await _index_definition(
        url,
        "strategy_position_ownership",
        "ix_strategy_position_ownership_rolling_plan_id",
    )
    assert ownership_index is not None
    assert "rolling_plan_id" in ownership_index

    constraints = {
        row[0]
        for row in await _fetch_all(
            url,
            "SELECT conname FROM pg_constraint WHERE conrelid = 'roll_plans'::regclass",
        )
    }
    for name in (
        "ck_roll_plans_status",
        "ck_roll_plans_quantities",
        "ck_roll_plans_close_filled",
        "ck_roll_plans_open_filled",
    ):
        assert name in constraints


async def test_active_plan_unique_until_terminal(migration_url: str) -> None:
    url = migration_url
    owner_id, account_id = await _insert_user_account(url)
    await _insert_plan(url, owner_id=owner_id, account_id=account_id, plan_id="roll-000000000001")

    with pytest.raises(IntegrityError):
        await _insert_plan(url, owner_id=owner_id, account_id=account_id, plan_id="roll-000000000002")

    await _execute(
        url,
        "UPDATE roll_plans SET status = 'COMPLETED' WHERE plan_id = 'roll-000000000001'",
    )
    await _insert_plan(url, owner_id=owner_id, account_id=account_id, plan_id="roll-000000000003")
    rows = await _fetch_all(url, "SELECT plan_id, status FROM roll_plans ORDER BY plan_id")
    assert [tuple(row) for row in rows] == [
        ("roll-000000000001", "COMPLETED"),
        ("roll-000000000003", "WAITING_EXEC_BAR"),
    ]


async def test_leg_uniqueness_fill_bound_and_cascade(migration_url: str) -> None:
    url = migration_url
    owner_id, account_id = await _insert_user_account(url)
    plan_pk = await _insert_plan(url, owner_id=owner_id, account_id=account_id, plan_id="roll-00000000000a")
    leg_pk = await _insert_leg(url, plan_pk=plan_pk, seq=1, quantity="5")

    with pytest.raises(IntegrityError):
        await _insert_leg(url, plan_pk=plan_pk, seq=1, quantity="5")
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "UPDATE roll_legs SET filled_qty = 6 WHERE id = :leg_pk",
            {"leg_pk": leg_pk},
        )

    await _execute(url, "DELETE FROM roll_plans WHERE id = :plan_pk", {"plan_pk": plan_pk})
    assert (await _fetch_all(url, "SELECT count(*) FROM roll_legs"))[0][0] == 0


async def test_downgrade_fail_closed_with_plan_data(migration_url: str) -> None:
    url = migration_url
    owner_id, account_id = await _insert_user_account(url)
    await _insert_plan(url, owner_id=owner_id, account_id=account_id, plan_id="roll-00000000000b")

    # 不能用 -1：head 之后还有 RC-B1（a9b8）。显式降级到本迁移的上一 revision，
    # 让 c7d8 的 fail-closed 真正执行（有计划数据时整条命令失败、版本保持 head）。
    proc = _alembic("downgrade", _PREVIOUS_REVISION, url=url)
    assert proc.returncode != 0
    assert "roll_plans" in (proc.stderr + proc.stdout)
    # 降级失败不得破坏已有结构。
    assert await _table_exists(url, "roll_plans") is True

    await _execute(url, "DELETE FROM roll_plans")


async def test_downgrade_and_reupgrade_round_trip(migration_url: str) -> None:
    url = migration_url
    # 显式目标 revision（head 之后还有 RC-B1 a9b8）；-1 只会降级最新迁移。
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    for table in _TABLES:
        assert await _table_exists(url, table) is False
    for table, column in (
        ("protective_orders", "roll_plan_id"),
        ("protective_orders", "roll_source_protective_id"),
        ("strategy_position_ownership", "rolling_plan_id"),
        ("strategy_position_ownership", "closed_for_roll_qty"),
    ):
        assert await _column_exists(url, table, column) is False

    _alembic_ok("upgrade", "head", url=url)
    for table in _TABLES:
        assert await _table_exists(url, table) is True
    assert await _column_exists(url, "protective_orders", "roll_plan_id") is True
    assert await _column_exists(url, "strategy_position_ownership", "rolling_plan_id") is True
