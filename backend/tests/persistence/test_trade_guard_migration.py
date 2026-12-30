"""Trade Guard 迁移：建表/约束/索引、空表回滚重放、非空降级 fail-closed。"""

from __future__ import annotations

import pytest

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import alembic_result as _alembic
from tests.persistence.alembic_helpers import current_head
from tests.persistence.alembic_helpers import fetch_all as _fetch_all
from tests.persistence.alembic_helpers import run_alembic as _alembic_ok

pytestmark = pytest.mark.db

_PARENT_REVISION = "d9e0f1a2b3c4"
_TABLES = ("account_trade_guards", "trade_controls", "trade_order_attempts")
_ACK_TABLE = "trade_guard_event_acks"
_E1_REVISION = "e1a2b3c4d5e6"


async def _table_exists(url: str, table: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
    return rows[0][0] is not None


async def _tg_columns(url: str, table: str) -> set[str]:
    rows = await _fetch_all(
        url,
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :table",
        {"table": table},
    )
    return {str(row[0]) for row in rows}


async def _tg_current_revision(url: str) -> str | None:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def test_upgrade_creates_tables_constraints_and_indexes() -> None:
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    assert await _tg_current_revision(url) == current_head()
    for table in _TABLES:
        assert await _table_exists(url, table) is True

    assert await _tg_columns(url, "account_trade_guards") == {
        "account_id",
        "config",
        "programmatic_approved",
        "approval_reference",
        "approved_at",
        "approved_by",
        "updated_at",
        "updated_by",
    }
    assert await _tg_columns(url, "trade_controls") == {
        "scope_key",
        "mode",
        "reason",
        "updated_by",
        "updated_at",
        "version",
    }
    assert {
        "attempt_id",
        "account_id",
        "action",
        "status",
        "trading_day",
        "submitted_at",
        "contract",
        "symbol",
        "direction",
        "offset",
        "price_type",
        "price",
        "quantity",
        "order_id",
        "source",
    }.issubset(await _tg_columns(url, "trade_order_attempts"))

    fks = await _fetch_all(
        url,
        """
        SELECT conrelid::regclass::text AS table_name, confdeltype
        FROM pg_constraint
        WHERE contype = 'f' AND conrelid::regclass::text IN
              ('account_trade_guards', 'trade_order_attempts')
        """,
    )
    actions = {str(row[0]): (row[1].decode() if isinstance(row[1], bytes) else str(row[1])) for row in fks}
    assert actions == {"account_trade_guards": "c", "trade_order_attempts": "n"}

    checks = await _fetch_all(
        url,
        """
        SELECT conrelid::regclass::text, pg_get_constraintdef(oid)
        FROM pg_constraint WHERE contype = 'c'
          AND conrelid::regclass::text IN ('trade_controls', 'trade_order_attempts')
        """,
    )
    definitions = " ".join(str(row[1]) for row in checks)
    assert "'ACTIVE'" in definitions and "'SUSPEND_OPEN'" in definitions and "'HALT_ALL'" in definitions
    assert "'PENDING'" in definitions and "'SUBMITTED'" in definitions and "'UNKNOWN'" in definitions
    assert "'ORDER'" in definitions and "'CANCEL'" in definitions

    indexes = await _fetch_all(
        url,
        "SELECT indexname FROM pg_indexes WHERE tablename = 'trade_order_attempts'",
    )
    names = {str(row[0]) for row in indexes}
    assert names == {
        "pk_trade_order_attempts",
        "uq_trade_order_attempts_attempt_id",
        "ix_trade_order_attempts_account_id",
        "ix_trade_order_attempts_account_submitted",
        "ix_trade_order_attempts_account_day_action",
        "ix_trade_order_attempts_dup",
    }


async def test_empty_tables_roundtrip_downgrade_upgrade() -> None:
    url = resolve_test_db_url()
    _alembic_ok("downgrade", _PARENT_REVISION, url=url)
    assert await _tg_current_revision(url) == _PARENT_REVISION
    for table in _TABLES:
        assert await _table_exists(url, table) is False
    assert await _table_exists(url, _ACK_TABLE) is False
    _alembic_ok("upgrade", "head", url=url)
    assert await _tg_current_revision(url) == current_head()
    for table in _TABLES:
        assert await _table_exists(url, table) is True
    assert await _table_exists(url, _ACK_TABLE) is True


async def test_event_ack_table_indexes_fks_and_partial_downgrade() -> None:
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    assert await _tg_current_revision(url) == current_head()
    assert await _table_exists(url, _ACK_TABLE) is True
    assert await _tg_columns(url, _ACK_TABLE) == {
        "user_id",
        "risk_event_id",
        "account_id",
        "acknowledged_at",
    }

    indexes = await _fetch_all(
        url,
        "SELECT indexname FROM pg_indexes WHERE tablename = 'trade_guard_event_acks'",
    )
    assert {str(row[0]) for row in indexes} == {
        "pk_trade_guard_event_acks",
        "ix_trade_guard_event_acks_user_account",
    }
    pk_rows = await _fetch_all(
        url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = 'trade_guard_event_acks'::regclass AND contype = 'p'",
    )
    assert "PRIMARY KEY (user_id, risk_event_id)" in str(pk_rows[0][0])

    fks = await _fetch_all(
        url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = 'trade_guard_event_acks'::regclass AND contype = 'f'",
    )
    fk_defs = " ".join(str(row[0]) for row in fks)
    assert "FOREIGN KEY (user_id) REFERENCES web_users(id) ON DELETE CASCADE" in fk_defs
    assert "FOREIGN KEY (risk_event_id) REFERENCES risk_events(id) ON DELETE CASCADE" in fk_defs
    assert "FOREIGN KEY (account_id) REFERENCES trade_accounts(id) ON DELETE CASCADE" in fk_defs

    # 下探到上一 head（e1a2b3c4d5e6）：只删除派生读状态表，Trade Guard 三表保留。
    _alembic_ok("downgrade", _E1_REVISION, url=url)
    assert await _tg_current_revision(url) == _E1_REVISION
    assert await _table_exists(url, _ACK_TABLE) is False
    for table in _TABLES:
        assert await _table_exists(url, table) is True

    _alembic_ok("upgrade", "head", url=url)
    assert await _tg_current_revision(url) == current_head()
    assert await _table_exists(url, _ACK_TABLE) is True


async def test_non_empty_downgrade_fails_closed_and_keeps_evidence() -> None:
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    _alembic_ok("downgrade", _PARENT_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)

    from tests.persistence.alembic_helpers import execute_sql

    await execute_sql(
        url,
        "INSERT INTO trade_controls (scope_key, mode, reason, updated_by, version) "
        "VALUES ('GLOBAL', 'HALT_ALL', 'migration test', 'test', 1)",
    )
    failed = _alembic("downgrade", _PARENT_REVISION, url=url)
    assert failed.returncode != 0
    assert "downgrade 拒绝" in failed.stderr
    assert await _tg_current_revision(url) == current_head()
    for table in _TABLES:
        assert await _table_exists(url, table) is True
    rows = await _fetch_all(url, "SELECT mode FROM trade_controls WHERE scope_key = 'GLOBAL'")
    assert [str(row[0]) for row in rows] == ["HALT_ALL"]

    await execute_sql(url, "DELETE FROM trade_controls")
    _alembic_ok("downgrade", _PARENT_REVISION, url=url)
    for table in _TABLES:
        assert await _table_exists(url, table) is False
    _alembic_ok("upgrade", "head", url=url)
    assert await _tg_current_revision(url) == current_head()
