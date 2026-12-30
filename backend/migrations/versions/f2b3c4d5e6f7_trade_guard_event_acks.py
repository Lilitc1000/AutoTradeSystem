"""交易保护风险事件已读状态（按登录用户 + 账号持久化）。

Revision ID: f2b3c4d5e6f7
Revises: e1a2b3c4d5e6
Create Date: 2026-12-30

新增 ``trade_guard_event_acks``：
- 主键 ``(user_id, risk_event_id)``；索引 ``(user_id, account_id)``；
- ``user_id`` / ``risk_event_id`` / ``account_id`` 分别 FK ``web_users`` /
  ``risk_events`` / ``trade_accounts``（删除父行时 CASCADE 清理派生读状态）；
- ``acknowledged_at`` 记录确认时间。

``risk_events`` 保持 append-only，本迁移不更新其行；已读状态是派生读状态。
因此 ``downgrade`` 允许直接删除 ``trade_guard_event_acks`` 表（不破坏风险事件
事实与审计证据）。

可重入：测试库可能由 ``Base.metadata.create_all`` 或 ``stamp 旧版本 → upgrade``
先行建表；本迁移按表是否存在条件建表，避免 DuplicateTable。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2b3c4d5e6f7"
down_revision: str | None = "e1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "trade_guard_event_acks"
_INDEX = "ix_trade_guard_event_acks_user_account"


def _table_exists(bind: sa.engine.Connection) -> bool:
    return bind.execute(sa.text("SELECT to_regclass(:name)"), {"name": f"public.{_TABLE}"}).scalar() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if _table_exists(bind):
        return
    op.create_table(
        _TABLE,
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("risk_event_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["web_users.id"],
            name="fk_trade_guard_event_acks_user_id_web_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["risk_event_id"],
            ["risk_events.id"],
            name="fk_trade_guard_event_acks_risk_event_id_risk_events",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["trade_accounts.id"],
            name="fk_trade_guard_event_acks_account_id_trade_accounts",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "risk_event_id", name="pk_trade_guard_event_acks"),
    )
    op.create_index(_INDEX, _TABLE, ["user_id", "account_id"], unique=False)


def downgrade() -> None:
    """已读状态是派生读状态；降级直接删除本表（不影响 risk_events 事实）。"""
    bind = op.get_bind()
    if _table_exists(bind):
        op.drop_table(_TABLE)
