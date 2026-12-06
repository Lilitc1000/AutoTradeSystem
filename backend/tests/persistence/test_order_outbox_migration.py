"""O1-A 迁移验证：``order_outbox`` 表/约束/索引与降级。

覆盖：

1. ``upgrade head`` 后表、字段默认值、唯一/检查约束、6 个索引（含部分索引条件）
   与 ``trade_accounts`` FK（ON DELETE SET NULL）存在；
2. ``outbox_id`` / ``idempotency_key`` 唯一；数量/状态/来源/腿/尝试次数检查约束生效；
3. 删除账号后行保留且 ``account_id`` 置 NULL；
4. 非空表 ``downgrade`` fail-closed；清空后 ``downgrade -1`` 删除表，再
   ``upgrade head`` 可重建（空测试库可执行）。

只在 ``_test`` 库执行（``resolve_test_db_url`` 拒绝非测试库）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import current_head

# 本模块验证 CLI 输出文本与跨进程隔离语义，保持 alembic 子进程执行
# （进程内化会改变语义，见 tests/persistence/conftest.py）
ALEMBIC_SUBPROCESS_ONLY = True

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
_TABLE = "order_outbox"
_PREVIOUS_REVISION = "c2d3e4f5a6b7"
# O4-A 加列迁移的父版本（本表由 d3e4f5a6b7c8 创建）。
_ORDER_OUTBOX_REVISION = "d3e4f5a6b7c8"
# O4-A 撤单/幂等列迁移（Wave S2-A 之前的 head）。
_ORDER_OUTBOX_CANCEL_REVISION = "e4f5a6b7c8d9"
_TEST_USER = "order-outbox-migration-user"

_INSERT_ACCOUNT = """
INSERT INTO trade_accounts (
    name, broker_id, user_id, encrypted_password, app_id,
    encrypted_auth_code, md_front, trade_front, is_active,
    created_at, updated_at
) VALUES (
    'outbox-migration-account', '9999', :user_id, 'x', '',
    '', 'tcp://a', 'tcp://a', false, now(), now()
) RETURNING id
"""

_INSERT_OUTBOX = """
INSERT INTO order_outbox (
    outbox_id, source, account_id, instance_id, idempotency_key, order_id,
    contract, symbol, direction, "offset", quantity, payload, expires_at
) VALUES (
    :outbox_id, :source, :account_id, 'manual', :idempotency_key, :order_id,
    'rb2701', 'rb', 'LONG', 'OPEN', :quantity,
    CAST(:payload AS jsonb), now() + interval '60 seconds'
) RETURNING id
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
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n"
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


async def _table_exists(url: str, table: str = _TABLE) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
    return rows[0][0] is not None


async def _column_names(url: str, table: str = _TABLE) -> set[str]:
    rows = await _fetch_all(
        url,
        "SELECT column_name FROM information_schema.columns WHERE table_name = :table",
        {"table": table},
    )
    return {str(row[0]) for row in rows}


async def _index_definition(url: str, index: str) -> str | None:
    rows = await _fetch_all(
        url,
        "SELECT indexdef FROM pg_indexes "
        "WHERE tablename = :table AND indexname = :index",
        {"table": _TABLE, "index": index},
    )
    return str(rows[0][0]) if rows else None


async def _current_revision(url: str) -> str | None:
    if not await _table_exists(url, "alembic_version"):
        return None
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def _ensure_head(url: str) -> None:
    """把测试库对齐到 head，并修复“有版本无表”的迁移链断裂。

    ``db`` fixture 的 ``Base.metadata.create_all`` 会先建出 ``order_outbox``
    但不推进 ``alembic_version``；若直接 ``upgrade head`` 会 DuplicateTable。
    测试库专用：表已存在但版本落后时先删表。

    反向场景（本批 P0 修复）：``alembic_version`` 已越过建表迁移
    （``d3e4f5a6b7c8``），但 ``order_outbox`` 表缺失——旧逻辑直接
    ``upgrade head`` 不会重跑建表迁移，而 ``e4f5a6b7c8d9`` 的 upgrade 在表
    缺失时会 fail-closed raise，导致 fixture setup/teardown 永久卡死。
    因此只要版本已在建表迁移或其下游而表不存在，就 stamp 回建表前一版，
    让 ``d3e4f5a6b7c8`` 重跑建表后再补齐后续迁移。
    """
    head = current_head()
    current = await _current_revision(url)
    exists = await _table_exists(url)
    if exists and current != head:
        await _execute(url, f'DROP TABLE "{_TABLE}" CASCADE')
        exists = False
    if not exists and current is not None and _revision_reaches_order_outbox(current):
        _alembic_ok("stamp", _PREVIOUS_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)


@lru_cache(maxsize=1)
def _script_directory() -> ScriptDirectory:
    """迁移脚本目录（只读解析一次；revision 关系判断复用）。"""
    return ScriptDirectory.from_config(Config(str(BACKEND_DIR / "alembic.ini")))


def _revision_reaches_order_outbox(revision: str) -> bool:
    """``revision`` 是否已越过建表迁移（即 ``order_outbox`` 本应存在）。

    沿 ``down_revision`` 链回溯到 ``d3e4f5a6b7c8``；命中说明当前版本在建表
    迁移或其下游，表缺失即“有版本无表”，需要回退重建。未知 revision 交给
    ``upgrade`` 报明确的链路错误，不在此静默猜测。
    """
    script = _script_directory()
    try:
        node = script.get_revision(revision)
    except Exception:  # noqa: BLE001 - 未知 revision 交由 upgrade 明确报错
        return False
    seen: set[str] = set()
    while node is not None and node.revision not in seen:
        if node.revision == _ORDER_OUTBOX_REVISION:
            return True
        seen.add(node.revision)
        down = node.down_revision
        node = script.get_revision(down) if isinstance(down, str) else None
    return False


async def _cleanup(url: str) -> None:
    if await _table_exists(url):
        await _execute(url, f'DELETE FROM "{_TABLE}"')
    await _execute(
        url, "DELETE FROM trade_accounts WHERE user_id = :user_id", {"user_id": _TEST_USER}
    )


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


async def _insert_account(url: str) -> int:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(_INSERT_ACCOUNT), {"user_id": _TEST_USER})
            return int(result.scalar_one())
    finally:
        await engine.dispose()


async def _insert_outbox(
    url: str,
    *,
    account_id: int | None,
    outbox_id: str = "ob-migration-1",
    idempotency_key: str = "idem-migration-1",
    source: str = "MANUAL",
    quantity: str = "1",
    order_id: str | None = None,
) -> int:
    values = {
        "outbox_id": outbox_id,
        "source": source,
        "account_id": account_id,
        "idempotency_key": idempotency_key,
        "order_id": order_id or f"manual-{idempotency_key}",
        "quantity": quantity,
        "payload": '{"price_type": "LIMIT"}',
    }
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(_INSERT_OUTBOX), values)
            return int(result.scalar_one())
    finally:
        await engine.dispose()


async def test_upgrade_creates_table_constraints_and_indexes(migration_url: str) -> None:
    url = migration_url
    assert await _table_exists(url) is True
    assert await _current_revision(url) == current_head()

    columns = {
        row[0]: (row[1], row[2], row[3])
        for row in await _fetch_all(
            url,
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_name = :table",
            {"table": _TABLE},
        )
    }
    assert columns["status"][0] == "character varying"
    assert columns["status"][1] == "NO"
    assert "PENDING" in str(columns["status"][2])
    assert columns["leg_no"][2] == "0"
    assert columns["leg_count"][2] == "1"
    assert columns["attempt_count"][2] == "0"
    assert columns["next_attempt_at"][1] == "NO"
    assert columns["expires_at"][1] == "NO"
    assert columns["payload"][0] == "jsonb"

    constraints = {
        row[0]: (
            row[1].decode() if isinstance(row[1], bytes) else row[1],
            row[2].decode() if isinstance(row[2], bytes) else row[2],
        )
        for row in await _fetch_all(
            url,
            "SELECT conname, contype, confdeltype FROM pg_constraint "
            "WHERE conrelid = CAST(:table AS regclass)",
            {"table": _TABLE},
        )
    }
    assert constraints["uq_order_outbox_id"][0] == "u"
    assert constraints["uq_order_outbox_idem"][0] == "u"
    for name in (
        "ck_order_outbox_status",
        "ck_order_outbox_source",
        "ck_order_outbox_qty",
        "ck_order_outbox_attempt",
        "ck_order_outbox_leg",
        "ck_order_outbox_account",
    ):
        assert constraints[name][0] == "c"
    # FK: trade_accounts ON DELETE SET NULL → confdeltype='n'
    assert any(
        contype == "f" and deltype == "n"
        for contype, deltype in constraints.values()
    )

    indexes = {
        row[0]: str(row[1])
        for row in await _fetch_all(
            url,
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :table",
            {"table": _TABLE},
        )
    }
    for name in (
        "ix_order_outbox_dispatch",
        "ix_order_outbox_ack_wait",
        "ix_order_outbox_account_status",
        "ix_order_outbox_batch",
        "ix_order_outbox_source_status",
        "ix_order_outbox_expires",
    ):
        assert name in indexes
    assert "WHERE" in indexes["ix_order_outbox_dispatch"]
    for status in ("PENDING", "PUBLISHED", "CLAIMED"):
        assert status in indexes["ix_order_outbox_dispatch"]
    assert "'PUBLISHED'" in indexes["ix_order_outbox_ack_wait"]
    assert "batch_id IS NOT NULL" in indexes["ix_order_outbox_batch"]


async def test_unique_and_check_constraints(migration_url: str) -> None:
    url = migration_url
    account_id = await _insert_account(url)
    await _insert_outbox(url, account_id=account_id)

    with pytest.raises(IntegrityError):
        await _insert_outbox(
            url, account_id=account_id, outbox_id="ob-migration-1", idempotency_key="other"
        )
    with pytest.raises(IntegrityError):
        await _insert_outbox(
            url,
            account_id=account_id,
            outbox_id="ob-other",
            idempotency_key="idem-migration-1",
        )
    with pytest.raises(IntegrityError):
        await _insert_outbox(
            url,
            account_id=account_id,
            outbox_id="ob-qty",
            idempotency_key="idem-qty",
            quantity="0",
        )
    with pytest.raises(IntegrityError):
        await _insert_outbox(
            url,
            account_id=account_id,
            outbox_id="ob-source",
            idempotency_key="idem-source",
            source="UNKNOWN",
        )
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "UPDATE order_outbox SET status = 'BAD' WHERE outbox_id = 'ob-migration-1'",
        )
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "UPDATE order_outbox SET leg_no = 1, leg_count = 1 "
            "WHERE outbox_id = 'ob-migration-1'",
        )
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "UPDATE order_outbox SET attempt_count = -1 "
            "WHERE outbox_id = 'ob-migration-1'",
        )


async def test_account_delete_sets_account_id_null(migration_url: str) -> None:
    url = migration_url
    account_id = await _insert_account(url)
    await _insert_outbox(url, account_id=account_id)

    await _execute(
        url,
        "DELETE FROM trade_accounts WHERE user_id = :user_id",
        {"user_id": _TEST_USER},
    )
    rows = await _fetch_all(
        url,
        "SELECT account_id, status FROM order_outbox WHERE outbox_id = 'ob-migration-1'",
    )
    assert rows[0][0] is None
    assert rows[0][1] == "PENDING"


async def test_upgrade_head_is_idempotent(migration_url: str) -> None:
    """迁移可重入：重复 ``upgrade head`` 不产生 DuplicateTable/Column。"""
    url = migration_url
    _alembic_ok("upgrade", "head", url=url)
    _alembic_ok("upgrade", "head", url=url)
    assert await _current_revision(url) == current_head()
    assert await _table_exists(url) is True


@pytest.mark.parametrize(
    "stale_revision",
    [_ORDER_OUTBOX_REVISION, _ORDER_OUTBOX_CANCEL_REVISION, current_head()],
)
async def test_ensure_head_recovers_when_version_ahead_but_table_missing(
    migration_url: str, stale_revision: str
) -> None:
    """P0：版本已前进但表缺失时，``_ensure_head`` 必须重建而非卡死。

    旧实现只在 ``current == head`` 时回退 stamp；版本停在建表迁移或其下游
    （如 ``d3e4``/``e4f5``）且表缺失时直接 ``upgrade head``，既不会重跑建表
    迁移，``e4f5`` 的 upgrade 还会因表缺失 fail-closed raise，fixture
    setup/teardown 永久卡死。
    """
    url = migration_url
    assert await _table_exists(url) is True
    assert await _current_revision(url) == current_head()

    # 模拟迁移链断在“有版本无表”。
    await _execute(url, f'DROP TABLE "{_TABLE}" CASCADE')
    _alembic_ok("stamp", stale_revision, url=url)
    assert await _current_revision(url) == stale_revision
    assert await _table_exists(url) is False

    await _ensure_head(url)

    assert await _table_exists(url) is True
    assert await _current_revision(url) == current_head()
    assert {"command_type", "target_order_id", "client_request_id"} <= (
        await _column_names(url)
    )


async def test_downgrade_fail_closed_when_non_empty_then_drop_and_recreate(
    migration_url: str,
) -> None:
    url = migration_url
    account_id = await _insert_account(url)
    await _insert_outbox(url, account_id=account_id)

    # O4-A 增量迁移（加列）可回退：ORDER 行不阻止删列，版本回到建表迁移。
    # 显式降到建表 revision，避免新 head（Wave S2-A）影响 "-1" 的落点。
    _alembic_ok("downgrade", _ORDER_OUTBOX_REVISION, url=url)
    assert await _table_exists(url) is True
    assert await _current_revision(url) == _ORDER_OUTBOX_REVISION

    # 建表迁移删表：非空表必须 fail-closed（不丢交易指令）。
    blocked = _alembic("downgrade", "-1", url=url)
    assert blocked.returncode != 0
    assert await _table_exists(url) is True
    assert await _current_revision(url) == _ORDER_OUTBOX_REVISION

    await _execute(url, f'DELETE FROM "{_TABLE}"')
    _alembic_ok("downgrade", "-1", url=url)
    assert await _table_exists(url) is False
    assert await _current_revision(url) == _PREVIOUS_REVISION

    _alembic_ok("upgrade", "head", url=url)
    assert await _table_exists(url) is True
    assert await _current_revision(url) == current_head()


# ---------------------------------------------------------------- O4-A 增量列

_INSERT_CANCEL_OUTBOX = """
INSERT INTO order_outbox (
    outbox_id, command_type, target_order_id, source, account_id, instance_id,
    idempotency_key, order_id, contract, symbol, direction, "offset", quantity,
    payload, status, expires_at
) VALUES (
    :outbox_id, 'CANCEL', :target_order_id, 'MANUAL', :account_id, 'manual',
    :idempotency_key, :order_id, 'rb2701', 'rb', 'LONG', 'OPEN', 1,
    CAST('{"command_type":"CANCEL"}' AS jsonb), :status, now() + interval '3600 seconds'
) RETURNING id
"""


async def _insert_cancel_outbox(
    url: str,
    *,
    account_id: int,
    outbox_id: str,
    target_order_id: str = "o-cancel-target",
    idempotency_key: str | None = None,
    status: str = "PENDING",
) -> None:
    values = {
        "outbox_id": outbox_id,
        "target_order_id": target_order_id,
        "account_id": account_id,
        "idempotency_key": idempotency_key or f"cancel-{outbox_id}",
        "order_id": f"cancel-{outbox_id}",
        "status": status,
    }
    await _execute(url, _INSERT_CANCEL_OUTBOX, values)


async def test_o4a_upgrade_adds_cancel_columns_constraints_and_indexes(
    migration_url: str,
) -> None:
    url = migration_url
    assert await _current_revision(url) == current_head()
    columns = {
        row[0]: (row[1], row[2], row[3])
        for row in await _fetch_all(
            url,
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_name = :table",
            {"table": _TABLE},
        )
    }
    assert columns["command_type"][1] == "NO"
    assert "ORDER" in str(columns["command_type"][2])
    assert columns["target_order_id"][1] == "YES"
    assert columns["client_request_id"][1] == "YES"

    constraints = {
        row[0]
        for row in await _fetch_all(
            url,
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = CAST(:table AS regclass) AND contype = 'c'",
            {"table": _TABLE},
        )
    }
    assert "ck_order_outbox_command_type" in constraints
    assert "ck_order_outbox_cancel_target" in constraints

    indexes = {
        row[0]: str(row[1])
        for row in await _fetch_all(
            url,
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :table",
            {"table": _TABLE},
        )
    }
    assert "UNIQUE" in indexes["uq_order_outbox_cancel_active"]
    assert "CANCEL" in indexes["uq_order_outbox_cancel_active"]
    for status in ("PENDING", "CLAIMED", "PUBLISHED"):
        assert status in indexes["uq_order_outbox_cancel_active"]
    assert "target_order_id IS NOT NULL" in indexes["ix_order_outbox_target_order"]
    assert "UNIQUE" in indexes["uq_order_outbox_client_request"]
    assert "client_request_id IS NOT NULL" in indexes["uq_order_outbox_client_request"]


async def test_o4a_cancel_target_check_and_active_unique(migration_url: str) -> None:
    url = migration_url
    account_id = await _insert_account(url)

    # CANCEL 必须带 target；ORDER 不得带 target。
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "INSERT INTO order_outbox (outbox_id, command_type, source, account_id, "
            "instance_id, idempotency_key, order_id, contract, symbol, direction, "
            '"offset", quantity, payload, expires_at) VALUES '
            "('ob-cancel-null', 'CANCEL', 'MANUAL', :account_id, 'manual', "
            "'idem-cancel-null', 'cancel-x', 'rb2701', 'rb', 'LONG', 'OPEN', 1, "
            "'{}'::jsonb, now() + interval '3600 seconds')",
            {"account_id": account_id},
        )
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "INSERT INTO order_outbox (outbox_id, command_type, target_order_id, "
            "source, account_id, instance_id, idempotency_key, order_id, contract, "
            'symbol, direction, "offset", quantity, payload, expires_at) VALUES '
            "('ob-order-target', 'ORDER', 'o-x', 'MANUAL', :account_id, 'manual', "
            "'idem-order-target', 'manual-x', 'rb2701', 'rb', 'LONG', 'OPEN', 1, "
            "'{}'::jsonb, now() + interval '60 seconds')",
            {"account_id": account_id},
        )

    await _insert_cancel_outbox(
        url, account_id=account_id, outbox_id="ob-cancel-1", target_order_id="o-1"
    )
    # 同一订单在途只能一行。
    with pytest.raises(IntegrityError):
        await _insert_cancel_outbox(
            url, account_id=account_id, outbox_id="ob-cancel-2", target_order_id="o-1"
        )
    # 终态后允许新行重试（不同 outbox_id 与幂等键）。
    await _execute(
        url,
        "UPDATE order_outbox SET status = 'ACKED', terminal_at = now() "
        "WHERE outbox_id = 'ob-cancel-1'",
    )
    await _insert_cancel_outbox(
        url, account_id=account_id, outbox_id="ob-cancel-3", target_order_id="o-1"
    )


async def test_o4a_client_request_id_unique_when_present(migration_url: str) -> None:
    url = migration_url
    account_id = await _insert_account(url)
    await _execute(
        url,
        "INSERT INTO order_outbox (outbox_id, source, account_id, instance_id, "
        "idempotency_key, order_id, contract, symbol, direction, \"offset\", "
        "quantity, payload, client_request_id, expires_at) VALUES "
        "('ob-client-1', 'MANUAL', :account_id, 'manual', 'idem-client-1', "
        "'manual-client-1', 'rb2701', 'rb', 'LONG', 'OPEN', 1, '{}'::jsonb, "
        "'req-1', now() + interval '60 seconds')",
        {"account_id": account_id},
    )
    with pytest.raises(IntegrityError):
        await _execute(
            url,
            "INSERT INTO order_outbox (outbox_id, source, account_id, instance_id, "
            "idempotency_key, order_id, contract, symbol, direction, \"offset\", "
            "quantity, payload, client_request_id, expires_at) VALUES "
            "('ob-client-2', 'MANUAL', :account_id, 'manual', 'idem-client-2', "
            "'manual-client-2', 'rb2701', 'rb', 'LONG', 'OPEN', 1, '{}'::jsonb, "
            "'req-1', now() + interval '60 seconds')",
            {"account_id": account_id},
        )


async def test_o4a_downgrade_fail_closed_with_cancel_rows(
    migration_url: str,
) -> None:
    url = migration_url
    account_id = await _insert_account(url)
    await _insert_cancel_outbox(url, account_id=account_id, outbox_id="ob-cancel-down")

    # 先显式降掉 Wave S2-A 新表（测试库无原文），再验证 O4-A 降级被撤单行阻断。
    _alembic_ok("downgrade", _ORDER_OUTBOX_CANCEL_REVISION, url=url)
    blocked = _alembic("downgrade", "-1", url=url)
    assert blocked.returncode != 0
    assert await _table_exists(url) is True
    assert await _current_revision(url) == _ORDER_OUTBOX_CANCEL_REVISION

    await _execute(url, f'DELETE FROM "{_TABLE}"')
    _alembic_ok("downgrade", "-1", url=url)
    assert await _current_revision(url) == _ORDER_OUTBOX_REVISION
    assert "command_type" not in await _column_names(url)


async def test_o4a_downgrade_fail_closed_with_client_request_id(
    migration_url: str,
) -> None:
    url = migration_url
    account_id = await _insert_account(url)
    await _execute(
        url,
        "INSERT INTO order_outbox (outbox_id, source, account_id, instance_id, "
        "idempotency_key, order_id, contract, symbol, direction, \"offset\", "
        "quantity, payload, client_request_id, expires_at) VALUES "
        "('ob-client-down', 'MANUAL', :account_id, 'manual', 'idem-client-down', "
        "'manual-client-down', 'rb2701', 'rb', 'LONG', 'OPEN', 1, '{}'::jsonb, "
        "'req-down', now() + interval '60 seconds')",
        {"account_id": account_id},
    )
    _alembic_ok("downgrade", _ORDER_OUTBOX_CANCEL_REVISION, url=url)
    blocked = _alembic("downgrade", "-1", url=url)
    assert blocked.returncode != 0
    assert await _current_revision(url) == _ORDER_OUTBOX_CANCEL_REVISION
