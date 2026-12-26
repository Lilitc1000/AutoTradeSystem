"""Batch A 验收 W-RU-05：Rolling Universe 迁移建表/约束/索引与 fail-closed 降级。

在 ``persistence`` 隔离临时库上执行（conftest 为每个迁移用例克隆 head 模板）：
- 先降级到父 revision（空表）再升级到 head：表/唯一键/索引/FK 动作完整；
- 唯一键重复插入被拒绝（snapshot policy+as_of、snapshot_hash、application 日唯一）；
- 存在任一 universe 行时 downgrade fail-closed 拒绝（保留表/版本）；
- 清空后 downgrade 成功，再 upgrade head 可重建（可重入）。
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import alembic_result as _alembic
from tests.persistence.alembic_helpers import current_head
from tests.persistence.alembic_helpers import execute_sql as _execute
from tests.persistence.alembic_helpers import fetch_all as _fetch_all
from tests.persistence.alembic_helpers import run_alembic as _alembic_ok

pytestmark = pytest.mark.db

_TABLES = (
    "universe_snapshots",
    "universe_snapshot_items",
    "strategy_instance_universes",
    "strategy_instance_universe_applications",
    "strategy_instance_universe_releases",
)
_PREVIOUS_REVISION = "b1c2d3e4f5a6"


async def _ru_mig_table_exists(url: str, table: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
    return rows[0][0] is not None


async def _ru_mig_current_revision(url: str) -> str | None:
    if not await _ru_mig_table_exists(url, "alembic_version"):
        return None
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def _ru_mig_reset_to_parent(url: str) -> None:
    """把当前 clone(head) 降到父 revision，验证升级路径本身。"""
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert await _ru_mig_current_revision(url) == _PREVIOUS_REVISION
    for table in _TABLES:
        assert await _ru_mig_table_exists(url, table) is False


async def _ru_mig_upgrade_head(url: str) -> None:
    _alembic_ok("upgrade", "head", url=url)
    assert await _ru_mig_current_revision(url) == current_head()


_SNAPSHOT_SQL = """
INSERT INTO universe_snapshots (
    policy_hash, as_of_trading_day, effective_trading_day, policy, members,
    member_count, candidate_count, catalog_digest, input_digest, snapshot_hash, evaluated_at
) VALUES (
    :policy_hash, :as_of, :effective, CAST('{}' AS jsonb), CAST('[]' AS jsonb),
    0, 0, :catalog, :input_digest, :snapshot_hash, now()
)
"""


async def _ru_mig_insert_snapshot(
    url: str,
    *,
    policy_hash: str = "a" * 64,
    as_of: str = "2026-01-09",
    effective: str = "2026-01-12",
    snapshot_hash: str = "b" * 64,
) -> None:
    await _execute(
        url,
        _SNAPSHOT_SQL,
        {
            "policy_hash": policy_hash,
            "as_of": date.fromisoformat(as_of),
            "effective": date.fromisoformat(effective),
            "catalog": "c" * 64,
            "input_digest": "d" * 64,
            "snapshot_hash": snapshot_hash,
        },
    )


async def test_upgrade_from_parent_creates_tables_constraints_and_indexes() -> None:
    url = resolve_test_db_url()
    await _ru_mig_reset_to_parent(url)
    await _ru_mig_upgrade_head(url)

    for table in _TABLES:
        assert await _ru_mig_table_exists(url, table) is True

    # 关键列存在
    expected_columns = {
        "universe_snapshots": {
            "id",
            "policy_hash",
            "as_of_trading_day",
            "effective_trading_day",
            "policy",
            "members",
            "member_count",
            "candidate_count",
            "catalog_digest",
            "input_digest",
            "snapshot_hash",
            "evaluated_at",
            "created_at",
        },
        "universe_snapshot_items": {
            "id",
            "snapshot_id",
            "symbol",
            "name",
            "eligibility_group",
            "decision",
            "reason_code",
            "reason_detail",
            "multiplier",
            "observed_days",
            "total_turnover_yuan",
            "avg_turnover_yuan",
            "threshold_yuan",
            "window_start",
            "window_end",
            "window_bars",
            "input_digest",
        },
        "strategy_instance_universes": {
            "instance_id",
            "policy_hash",
            "policy",
            "current_application_id",
            "staged_application_id",
            "initialized_at",
            "initial_seed_allowed",
            "active_symbols",
            "exit_only_symbols",
            "staged_members",
            "staged_removed",
            "entry_blocked",
            "entry_blocked_reason",
            "revision",
            "last_evaluated_for",
            "updated_at",
        },
        "strategy_instance_universe_applications": {
            "id",
            "instance_id",
            "snapshot_id",
            "policy_hash",
            "as_of_trading_day",
            "effective_trading_day",
            "status",
            "target_members",
            "deferred_members",
            "applied_active",
            "applied_exit_only",
            "reason",
            "error",
            "staged_at",
            "applied_at",
            "created_at",
        },
        "strategy_instance_universe_releases": {
            "id",
            "instance_id",
            "symbol",
            "removed_effective_day",
            "released_at",
            "reason",
        },
    }
    for table, expected in expected_columns.items():
        rows = await _fetch_all(
            url,
            "SELECT column_name FROM information_schema.columns WHERE table_name = :table",
            {"table": table},
        )
        assert expected <= {str(row[0]) for row in rows}, table

    # 唯一键/索引
    for table, index in (
        ("universe_snapshots", "uq_universe_snapshots_policy_as_of"),
        ("universe_snapshots", "uq_universe_snapshots_snapshot_hash"),
        ("universe_snapshots", "ix_universe_snapshots_as_of"),
        ("universe_snapshot_items", "uq_universe_snapshot_items_snapshot_symbol"),
        ("strategy_instance_universe_applications", "uq_strategy_instance_universe_apps_day"),
        ("strategy_instance_universe_applications", "ix_strategy_instance_universe_apps_instance_status"),
        ("strategy_instance_universe_releases", "uq_strategy_instance_universe_releases_key"),
        ("strategy_instance_universe_releases", "ix_strategy_instance_universe_releases_instance"),
    ):
        rows = await _fetch_all(
            url,
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :table AND indexname = :index",
            {"table": table, "index": index},
        )
        assert rows, f"missing index {index}"
        if index.startswith("uq_"):
            assert "UNIQUE" in str(rows[0][1])

    # FK 删除动作：items→snapshots CASCADE(c)；applications→snapshots RESTRICT(r)；
    # universes/applications/releases→instances CASCADE(c)。
    fk_rows = await _fetch_all(
        url,
        "SELECT c.conname, c.confdeltype, t.relname AS child, rt.relname AS parent "
        "FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid JOIN pg_class rt ON rt.oid=c.confrelid "
        "WHERE c.contype='f' AND t.relname = ANY(CAST(:tables AS text[]))",
        {"tables": list(_TABLES)},
    )

    def _ru_text(value: object) -> str:
        return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)

    fks = {(_ru_text(row[2]), _ru_text(row[3])): _ru_text(row[1]) for row in fk_rows}
    assert fks[("universe_snapshot_items", "universe_snapshots")] == "c"
    assert fks[("strategy_instance_universes", "strategy_instances")] == "c"
    assert fks[("strategy_instance_universe_applications", "strategy_instances")] == "c"
    assert fks[("strategy_instance_universe_applications", "universe_snapshots")] == "r"
    assert fks[("strategy_instance_universe_releases", "strategy_instances")] == "c"

    # CHECK 约束存在（按表达式断言；ORM/migration 命名约定可能给名字加表前缀）。
    rows = await _fetch_all(
        url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE contype='c' "
        "AND conrelid::regclass::text = ANY(CAST(:tables AS text[]))",
        {"tables": list(_TABLES)},
    )
    definitions = [row[0].decode() if isinstance(row[0], (bytes, bytearray)) else str(row[0]) for row in rows]
    assert any("member_count >= 0" in item for item in definitions)
    assert any("candidate_count >= 0" in item for item in definitions)
    assert any("decision" in item and "MEMBER" in item and "NOT_CANDIDATE" in item for item in definitions)
    assert any("status" in item and "PENDING" in item and "BLOCKED_GLOBAL" in item for item in definitions)
    assert any("revision >= 0" in item for item in definitions)


async def test_unique_constraints_reject_duplicates() -> None:
    url = resolve_test_db_url()
    await _ru_mig_insert_snapshot(url)
    # same (policy_hash, as_of) → unique violation (even with different snapshot_hash)
    with pytest.raises(IntegrityError):
        await _ru_mig_insert_snapshot(url, snapshot_hash="e" * 64)
    # same snapshot_hash → unique violation
    with pytest.raises(IntegrityError):
        await _ru_mig_insert_snapshot(url, policy_hash="f" * 64, as_of="2026-01-08", snapshot_hash="b" * 64)
    # 不同 policy/as_of/hash → 允许
    await _ru_mig_insert_snapshot(url, policy_hash="1" * 64, as_of="2026-01-08", snapshot_hash="2" * 64)


async def test_downgrade_fail_closed_with_snapshot_row_then_empty_drop_and_recreate() -> None:
    url = resolve_test_db_url()
    await _ru_mig_insert_snapshot(url)

    # 显式降到本迁移的上一 revision：head 之后新增迁移时，"-1" 只会降最新迁移。
    blocked = _alembic("downgrade", _PREVIOUS_REVISION, url=url)
    assert blocked.returncode != 0
    assert (
        "Rolling Universe" in f"{blocked.stdout}\n{blocked.stderr}" or "拒绝" in f"{blocked.stdout}\n{blocked.stderr}"
    )
    # 表与版本保持 head；行仍在。
    assert await _ru_mig_current_revision(url) == current_head()
    for table in _TABLES:
        assert await _ru_mig_table_exists(url, table) is True
    rows = await _fetch_all(url, "SELECT count(*) FROM universe_snapshots")
    assert int(rows[0][0]) == 1

    await _execute(url, "DELETE FROM universe_snapshots")
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert await _ru_mig_current_revision(url) == _PREVIOUS_REVISION
    for table in _TABLES:
        assert await _ru_mig_table_exists(url, table) is False

    await _ru_mig_upgrade_head(url)
    for table in _TABLES:
        assert await _ru_mig_table_exists(url, table) is True


async def test_empty_downgrade_and_upgrade_are_reentrant() -> None:
    url = resolve_test_db_url()
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert await _ru_mig_current_revision(url) == _PREVIOUS_REVISION
    await _ru_mig_upgrade_head(url)
    # 重复 upgrade head 幂等（无表已存在错误）。
    _alembic_ok("upgrade", "head", url=url)
    assert await _ru_mig_current_revision(url) == current_head()
