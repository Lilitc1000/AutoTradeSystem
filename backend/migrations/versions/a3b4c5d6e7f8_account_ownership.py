"""交易账号 owner / 每用户激活 / 订单账号归属（M4-F-3）

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
Create Date: 2026-11-03

downgrade（F-108）：删除 ``orders.account_id`` / ``trade_accounts.owner_id``
前统计非 NULL 行并写 audit；有数据时默认 fail-closed。``owner_id`` 在升级时
已回填（通常全非 NULL），因此默认降级被拒绝属于预期，必须显式设置
``ATS_ALLOW_ACCOUNT_SCOPE_DOWNGRADE=1`` 且 ``ATS_DOWNGRADE_BACKUP_CONFIRMED=1``
并在备份确认后才继续删除；绝不静默删除/合并归属数据。被拒绝时 blocked 审计
走独立连接提交，迁移事务回滚后仍可追溯。
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from typing import TypedDict

import sqlalchemy as sa
from alembic import op

revision: str = "a3b4c5d6e7f8"
down_revision: str | None = "f2a3b4c5d6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCOPE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("orders", "account_id"),
    ("trade_accounts", "owner_id"),
)
_ALLOW_ENV = "ATS_ALLOW_ACCOUNT_SCOPE_DOWNGRADE"
_BACKUP_ENV = "ATS_DOWNGRADE_BACKUP_CONFIRMED"
_ACTOR_ENV = "ATS_DOWNGRADE_ACTOR"
_BLOCKED_ACTION = "migration.account_scope_downgrade_blocked"
_DOWNGRADE_ACTION = "migration.account_scope_downgrade"


class _ScopeCount(TypedDict):
    table: str
    column: str
    count: int


def _scope_counts() -> list[_ScopeCount]:
    """统计待删除归属列的非 NULL 行数（只读，不改数据）。"""
    bind = op.get_bind()
    counts: list[_ScopeCount] = []
    for table, column in _SCOPE_COLUMNS:
        count = bind.execute(
            sa.text(f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL")
        ).scalar_one()
        counts.append({"table": table, "column": column, "count": count})
    return counts


def _scope_auth() -> dict[str, bool]:
    return {
        "allow_env": os.getenv(_ALLOW_ENV) == "1",
        "backup_confirmed_env": os.getenv(_BACKUP_ENV) == "1",
    }


def _scope_actor() -> str:
    # audit_log.actor 是 varchar(64)，超长值截断，避免审计写入失败。
    return (os.getenv(_ACTOR_ENV) or "migration")[:64]


def _write_audit(action: str, detail: dict[str, object]) -> None:
    """在迁移事务内写审计（与降级动作同生共死）。"""
    op.get_bind().execute(
        sa.text(
            "INSERT INTO audit_log (action, actor, detail, created_at) "
            "VALUES (:action, :actor, CAST(:detail AS jsonb), now())"
        ),
        {
            "action": action,
            "actor": _scope_actor(),
            "detail": json.dumps(detail, ensure_ascii=False),
        },
    )


def _write_audit_committed(action: str, detail: dict[str, object]) -> None:
    """用独立连接提交审计：blocked 分支随后抛错回滚迁移事务，审计必须留痕。"""
    engine = getattr(op.get_bind(), "engine", None)
    if engine is None:  # offline 模式没有真实连接
        return
    with engine.connect() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO audit_log (action, actor, detail, created_at) "
                "VALUES (:action, :actor, CAST(:detail AS jsonb), now())"
            ),
            {
                "action": action,
                "actor": _scope_actor(),
                "detail": json.dumps(detail, ensure_ascii=False),
            },
        )
        connection.commit()


def _blocked_message(counts: list[_ScopeCount], total: int) -> str:
    detail = ", ".join(
        f"{row['table']}.{row['column']}={row['count']}" for row in counts
    )
    return (
        f"无法回滚 {revision}：仍有 {total} 行账号归属数据（{detail}），"
        "删除这些列会丢失账号/订单归属，已中止且未删除任何行。"
        "注意 trade_accounts.owner_id 在升级后通常全非 NULL，默认降级被拒绝"
        "属于预期行为。"
        f"如已完成备份并确认，请显式设置 {_ALLOW_ENV}=1 与 {_BACKUP_ENV}=1 后重试。"
    )


def _guard_account_scope_downgrade() -> None:
    counts = _scope_counts()
    total = sum(int(row["count"]) for row in counts)
    auth = _scope_auth()
    detail: dict[str, object] = {
        "revision": revision,
        "tables": counts,
        "total_count": total,
        "auth": auth,
        "actor": _scope_actor(),
    }
    if total == 0:
        detail["reason"] = "no_account_scope_rows"
        _write_audit(_DOWNGRADE_ACTION, detail)
        return
    if not (auth["allow_env"] and auth["backup_confirmed_env"]):
        detail["reason"] = "blocked_missing_explicit_opt_in"
        _write_audit_committed(_BLOCKED_ACTION, detail)
        raise RuntimeError(_blocked_message(counts, total))
    detail["reason"] = "explicit_opt_in_with_backup_confirmed"
    _write_audit(_DOWNGRADE_ACTION, detail)


def upgrade() -> None:
    op.add_column("trade_accounts", sa.Column("owner_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_trade_accounts_owner_id_web_users",
        "trade_accounts",
        "web_users",
        ["owner_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_trade_accounts_owner_id", "trade_accounts", ["owner_id"], unique=False)
    # 历史账号归到首个管理员，避免升级后没有 owner 的账号无法被普通用户识别。
    op.execute(
        "UPDATE trade_accounts SET owner_id = ("
        " SELECT id FROM web_users WHERE role = 'admin' ORDER BY id LIMIT 1"
        ") WHERE owner_id IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_trade_accounts_owner_active "
        "ON trade_accounts (owner_id) WHERE is_active AND owner_id IS NOT NULL"
    )
    op.add_column("orders", sa.Column("account_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_orders_account_id_trade_accounts",
        "orders",
        "trade_accounts",
        ["account_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_orders_account_id", "orders", ["account_id"], unique=False)


def downgrade() -> None:
    # F-108：删除归属列前统计非 NULL 行；有数据默认 fail-closed，
    # 只有双开关 + 备份确认才允许继续（不删除/合并任何归属数据）。
    _guard_account_scope_downgrade()
    op.drop_index("ix_orders_account_id", table_name="orders")
    op.drop_constraint("fk_orders_account_id_trade_accounts", "orders", type_="foreignkey")
    op.drop_column("orders", "account_id")
    op.execute("DROP INDEX IF EXISTS uq_trade_accounts_owner_active")
    op.drop_index("ix_trade_accounts_owner_id", table_name="trade_accounts")
    op.drop_constraint("fk_trade_accounts_owner_id_web_users", "trade_accounts", type_="foreignkey")
    op.drop_column("trade_accounts", "owner_id")
