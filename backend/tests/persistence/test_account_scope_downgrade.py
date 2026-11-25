"""F-108：账号归属列 downgrade 的 fail-closed、显式开关与审计验证。

覆盖两条迁移：

- ``f8a9b0c1d2e3``：``trades/daily_pnl/settlements.account_id``；
- ``a3b4c5d6e7f8``：``orders.account_id`` / ``trade_accounts.owner_id``。

验证矩阵：

1. 有数据且无开关 → downgrade 非 0，列仍存在，写 blocked 审计；
2. 只设置 ``ATS_ALLOW_ACCOUNT_SCOPE_DOWNGRADE=1``（缺备份确认）→ 仍拒绝；
3. 双开关 + 备份确认 → 成功删除列，审计记录 counts / actor / reason；
4. 空库 → 无需开关即可降级；
5. ``a3b4`` 的 ``owner_id`` 升级后通常全非 NULL，默认拒绝时须有明确提示。

所有用例在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test``
库），结束后恢复 head 并清理测试行，避免污染后续测试。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

# 本模块验证 CLI 输出文本与跨进程隔离语义，保持 alembic 子进程执行
# （进程内化会改变语义，见 tests/persistence/conftest.py）
ALEMBIC_SUBPROCESS_ONLY = True

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]

_ALLOW_ENV = "ATS_ALLOW_ACCOUNT_SCOPE_DOWNGRADE"
_BACKUP_ENV = "ATS_DOWNGRADE_BACKUP_CONFIRMED"
_ACTOR_ENV = "ATS_DOWNGRADE_ACTOR"
_BLOCKED_ACTION = "migration.account_scope_downgrade_blocked"
_DOWNGRADE_ACTION = "migration.account_scope_downgrade"

_TEST_PREFIX = "scope-down-%"
_ACCOUNT_ID = 990001
_WEB_USER_ID = 990001
_ORDER_PK = 990001
_ORDER_ID = "scope-down-order-990001"
_INSTANCE_ID = "scope-down-instance"
_SETTLEMENT_SOURCE = "scope-down-source"

_INSERT_WEB_USER = """
INSERT INTO web_users (
    id, username, password_hash, role, status, live_enabled, token_version, created_at
) VALUES (
    :id, :username, 'x', 'admin', 'active', false, 0, now()
)
"""

_INSERT_ACCOUNT = """
INSERT INTO trade_accounts (
    id, owner_id, name, broker_id, user_id, encrypted_password, app_id,
    encrypted_auth_code, md_front, trade_front, is_active, created_at, updated_at
) VALUES (
    :id, :owner_id, :name, '9999', :user_id, 'x', '', '',
    'tcp://md', 'tcp://td', false, now(), now()
)
"""

_INSERT_ORDER = """
INSERT INTO orders (
    id, order_id, idempotency_key, account_id, instance_id, contract, symbol,
    direction, "offset", quantity, price_type, status, filled_quantity,
    created_at, updated_at
) VALUES (
    :id, :order_id, :idempotency_key, :account_id, :instance_id, 'rb2510', 'rb',
    'BUY', 'OPEN', 1, 'LIMIT', 'FILLED', 1, now(), now()
)
"""

_INSERT_TRADE = """
INSERT INTO trades (
    id, order_pk, account_id, quantity, price, commission, trade_id, ts, created_at
) VALUES (
    :id, :order_pk, :account_id, 1, 3600, 0, :trade_id, now(), now()
)
"""

_INSERT_DAILY_PNL = """
INSERT INTO daily_pnl (
    id, account_id, instance_id, date, realized, unrealized, equity, created_at
) VALUES (
    :id, :account_id, :instance_id, '2026-01-02 00:00:00+08', 0, 0, 100000, now()
)
"""

_INSERT_SETTLEMENT = """
INSERT INTO settlements (
    id, account_id, date, source, diff_summary, imported_at
) VALUES (
    :id, :account_id, '2026-01-02 00:00:00+08', :source, '{}', now()
)
"""


def _alembic(
    *args: str, url: str, extra_env: Mapping[str, str] | None = None
) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=_alembic_env(url, extra_env),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n"
        f"{proc.stderr}\n{proc.stdout}"
    )


def _alembic_failure(
    *args: str, url: str, extra_env: Mapping[str, str] | None = None
) -> str:
    """执行预期失败的 alembic 命令，返回输出（stderr+stdout）供断言。"""
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=_alembic_env(url, extra_env),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, f"alembic {' '.join(args)} 本应失败但成功：{proc.stdout}"
    return f"{proc.stderr}\n{proc.stdout}"


def _alembic_env(url: str, extra_env: Mapping[str, str] | None) -> dict[str, str]:
    """构造 alembic 子进程环境：默认清空开关，避免宿主环境串入。"""
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"}
    for key in (_ALLOW_ENV, _BACKUP_ENV, _ACTOR_ENV):
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return env


async def _execute(
    url: str, statements: tuple[tuple[str, dict[str, Any]], ...]
) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for sql, params in statements:
                await conn.execute(text(sql), params)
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


async def _cleanup(url: str) -> None:
    """删除本文件插入的测试行与审计（不改动其他测试数据）。"""
    await _execute(
        url,
        (
            (
                "DELETE FROM trades WHERE order_pk IN ("
                "SELECT id FROM orders WHERE order_id LIKE :prefix)",
                {"prefix": _TEST_PREFIX},
            ),
            ("DELETE FROM daily_pnl WHERE instance_id LIKE :prefix", {"prefix": _TEST_PREFIX}),
            (
                "DELETE FROM settlements WHERE source LIKE :prefix",
                {"prefix": _TEST_PREFIX},
            ),
            ("DELETE FROM orders WHERE order_id LIKE :prefix", {"prefix": _TEST_PREFIX}),
            (
                "DELETE FROM trade_accounts WHERE user_id LIKE :prefix",
                {"prefix": _TEST_PREFIX},
            ),
            # 防止 upgrade head 的 owner 回填把其他账号挂到测试用户上，
            # 删除测试用户时被 ON DELETE CASCADE 误删。
            (
                "UPDATE trade_accounts SET owner_id = NULL WHERE owner_id = :user_id",
                {"user_id": _WEB_USER_ID},
            ),
            ("DELETE FROM web_users WHERE username LIKE :prefix", {"prefix": _TEST_PREFIX}),
            (
                "DELETE FROM audit_log WHERE action IN (:blocked, :downgrade)",
                {"blocked": _BLOCKED_ACTION, "downgrade": _DOWNGRADE_ACTION},
            ),
        ),
    )


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic("upgrade", "head", url=url)
        await _cleanup(url)


async def _seed_wave2_scope(url: str) -> None:
    """seed 三张表各 1 行带 account_id 的账本数据。"""
    await _cleanup(url)
    await _execute(
        url,
        (
            (
                _INSERT_ACCOUNT,
                {
                    "id": _ACCOUNT_ID,
                    "owner_id": None,
                    "name": "scope-down-account",
                    "user_id": "scope-down-user",
                },
            ),
            (
                _INSERT_ORDER,
                {
                    "id": _ORDER_PK,
                    "order_id": _ORDER_ID,
                    "idempotency_key": "scope-down-key-990001",
                    "account_id": _ACCOUNT_ID,
                    "instance_id": _INSTANCE_ID,
                },
            ),
            (
                _INSERT_TRADE,
                {
                    "id": _ORDER_PK,
                    "order_pk": _ORDER_PK,
                    "account_id": _ACCOUNT_ID,
                    "trade_id": "scope-down-trade-990001",
                },
            ),
            (
                _INSERT_DAILY_PNL,
                {
                    "id": _ORDER_PK,
                    "account_id": _ACCOUNT_ID,
                    "instance_id": _INSTANCE_ID,
                },
            ),
            (
                _INSERT_SETTLEMENT,
                {
                    "id": _ORDER_PK,
                    "account_id": _ACCOUNT_ID,
                    "source": _SETTLEMENT_SOURCE,
                },
            ),
        ),
    )


async def _seed_ownership_scope(url: str) -> None:
    """seed 1 个 owner 账号 + 1 条带 account_id 的订单。"""
    await _cleanup(url)
    await _execute(
        url,
        (
            (
                _INSERT_WEB_USER,
                {"id": _WEB_USER_ID, "username": "scope-down-admin"},
            ),
            (
                _INSERT_ACCOUNT,
                {
                    "id": _ACCOUNT_ID,
                    "owner_id": _WEB_USER_ID,
                    "name": "scope-down-owned-account",
                    "user_id": "scope-down-owned-user",
                },
            ),
            (
                _INSERT_ORDER,
                {
                    "id": _ORDER_PK,
                    "order_id": _ORDER_ID,
                    "idempotency_key": "scope-down-key-990001",
                    "account_id": _ACCOUNT_ID,
                    "instance_id": _INSTANCE_ID,
                },
            ),
        ),
    )


async def _columns(url: str, table: str) -> set[str]:
    rows = await _fetch_all(
        url,
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_name = :table AND column_name IN ('account_id', 'owner_id')
        """,
        {"table": table},
    )
    return {row.column_name for row in rows}


async def _version(url: str) -> str:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert len(rows) == 1
    return str(rows[0].version_num)


async def _latest_audit(url: str, action: str) -> Any:
    rows = await _fetch_all(
        url,
        """
        SELECT action, actor, detail
        FROM audit_log
        WHERE action = :action
        ORDER BY id DESC
        LIMIT 1
        """,
        {"action": action},
    )
    assert rows, f"未找到审计 {action}"
    return rows[0]


async def test_wave2_downgrade_blocks_when_scope_rows_exist(alembic_env: str) -> None:
    """有数据且无开关：降级失败、列保留、blocked 审计含 counts 与 auth flags。"""
    url = alembic_env
    await _seed_wave2_scope(url)
    version_before = await _version(url)

    output = _alembic_failure("downgrade", "e7f8a9b0c1d2", url=url)

    assert "无法回滚 f8a9b0c1d2e3" in output
    assert "trades.account_id=1" in output
    assert "daily_pnl.account_id=1" in output
    assert "settlements.account_id=1" in output
    assert _ALLOW_ENV in output
    assert _BACKUP_ENV in output
    for table in ("trades", "daily_pnl", "settlements"):
        assert "account_id" in await _columns(url, table)
    assert await _version(url) == version_before

    audit = await _latest_audit(url, _BLOCKED_ACTION)
    assert audit.actor == "migration"
    detail = audit.detail
    assert detail["total_count"] == 3
    assert detail["auth"] == {"allow_env": False, "backup_confirmed_env": False}
    assert {
        (row["table"], row["column"], row["count"]) for row in detail["tables"]
    } == {
        ("trades", "account_id", 1),
        ("daily_pnl", "account_id", 1),
        ("settlements", "account_id", 1),
    }


async def test_wave2_downgrade_rejects_allow_without_backup(alembic_env: str) -> None:
    """只有 ATS_ALLOW_ACCOUNT_SCOPE_DOWNGRADE=1、缺备份确认 → 仍拒绝。"""
    url = alembic_env
    await _seed_wave2_scope(url)
    version_before = await _version(url)

    output = _alembic_failure(
        "downgrade",
        "e7f8a9b0c1d2",
        url=url,
        extra_env={_ALLOW_ENV: "1"},
    )

    assert "无法回滚 f8a9b0c1d2e3" in output
    assert _BACKUP_ENV in output
    for table in ("trades", "daily_pnl", "settlements"):
        assert "account_id" in await _columns(url, table)
    assert await _version(url) == version_before

    audit = await _latest_audit(url, _BLOCKED_ACTION)
    assert audit.detail["auth"] == {
        "allow_env": True,
        "backup_confirmed_env": False,
    }


async def test_wave2_downgrade_succeeds_with_switches_and_audits_counts(
    alembic_env: str,
) -> None:
    """双开关 + 备份确认：成功删除列，审计记录 counts / actor / reason。"""
    url = alembic_env
    await _seed_wave2_scope(url)
    counts_before = {
        table: (await _fetch_all(url, f"SELECT count(*) AS total FROM {table}"))[0].total
        for table in ("trades", "daily_pnl", "settlements")
    }

    _alembic(
        "downgrade",
        "e7f8a9b0c1d2",
        url=url,
        extra_env={_ALLOW_ENV: "1", _BACKUP_ENV: "1", _ACTOR_ENV: "test-actor"},
    )

    for table in ("trades", "daily_pnl", "settlements"):
        assert "account_id" not in await _columns(url, table)
    assert await _version(url) == "e7f8a9b0c1d2"

    audit = await _latest_audit(url, _DOWNGRADE_ACTION)
    assert audit.actor == "test-actor"
    assert audit.detail["total_count"] == 3
    assert audit.detail["actor"] == "test-actor"
    assert audit.detail["reason"] == "explicit_opt_in_with_backup_confirmed"
    assert audit.detail["auth"] == {
        "allow_env": True,
        "backup_confirmed_env": True,
    }

    # 降级不得删除账本行（只删列）。
    for table in ("trades", "daily_pnl", "settlements"):
        rows = await _fetch_all(url, f"SELECT count(*) AS total FROM {table}")
        assert rows[0].total == counts_before[table]


async def test_wave2_downgrade_allows_empty_scope_without_switches(
    alembic_env: str,
) -> None:
    """空库：无需开关即可降级，审计记录 count=0。"""
    url = alembic_env
    await _cleanup(url)
    version_before = await _version(url)
    assert version_before != "e7f8a9b0c1d2"

    _alembic("downgrade", "e7f8a9b0c1d2", url=url)

    for table in ("trades", "daily_pnl", "settlements"):
        assert "account_id" not in await _columns(url, table)
    assert await _version(url) == "e7f8a9b0c1d2"

    audit = await _latest_audit(url, _DOWNGRADE_ACTION)
    assert audit.detail["total_count"] == 0
    assert audit.detail["reason"] == "no_account_scope_rows"


async def test_ownership_downgrade_blocks_and_warns_owner_backfill(
    alembic_env: str,
) -> None:
    """有 owner/订单归属数据且无开关：拒绝并提示 owner_id 通常全非 NULL。"""
    url = alembic_env
    await _seed_ownership_scope(url)
    version_before = await _version(url)

    output = _alembic_failure("downgrade", "f2a3b4c5d6e7", url=url)

    assert "无法回滚 a3b4c5d6e7f8" in output
    assert "orders.account_id=1" in output
    assert "trade_accounts.owner_id=1" in output
    assert "owner_id 在升级后通常全非 NULL" in output
    assert "account_id" in await _columns(url, "orders")
    assert "owner_id" in await _columns(url, "trade_accounts")
    assert await _version(url) == version_before

    audit = await _latest_audit(url, _BLOCKED_ACTION)
    assert audit.detail["total_count"] == 2
    assert {
        (row["table"], row["column"], row["count"]) for row in audit.detail["tables"]
    } == {
        ("orders", "account_id", 1),
        ("trade_accounts", "owner_id", 1),
    }


async def test_ownership_downgrade_succeeds_with_switches(alembic_env: str) -> None:
    """双开关 + 备份确认：成功删除 orders.account_id 与 trade_accounts.owner_id。"""
    url = alembic_env
    await _seed_ownership_scope(url)

    _alembic(
        "downgrade",
        "f2a3b4c5d6e7",
        url=url,
        extra_env={_ALLOW_ENV: "1", _BACKUP_ENV: "1", _ACTOR_ENV: "test-actor"},
    )

    assert "account_id" not in await _columns(url, "orders")
    assert "owner_id" not in await _columns(url, "trade_accounts")
    assert await _version(url) == "f2a3b4c5d6e7"

    audit = await _latest_audit(url, _DOWNGRADE_ACTION)
    assert audit.actor == "test-actor"
    assert audit.detail["total_count"] == 2
    assert audit.detail["reason"] == "explicit_opt_in_with_backup_confirmed"
