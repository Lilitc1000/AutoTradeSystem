"""结算单拉取作业增加窗口 profile 归属（F80-D 后续）。

Revision ID: d7e8f9a0b1c2
Revises: c6d7e8f9a0b1
Create Date: 2026-11-26

背景：job 的 ``next_attempt_at``/``window_deadline`` 在入队时按账号
``trade_accounts.ctp_session_profile`` 计算为精确窗口。账号 profile 从
STANDARD 切到 DAY_ONLY（或反向）后，旧 PENDING job 的窗口会与新的服务
时间不符，既可能永远不 due，也可能在旧 deadline 后变成死 job。

本迁移只新增 ``ctp_session_profile`` 列并回填：
- 新增列 ``String(16) NOT NULL DEFAULT 'STANDARD'``；
- 按 ``account_id`` join ``trade_accounts`` 回填账号当前 profile；
- 找不到账号（或账号 profile 为空）的行保留默认 ``STANDARD``；
- 不改账号自身 profile，不改任何 job 状态/窗口字段。

downgrade 只删除该列；窗口字段本身仍在，旧版本按既有逻辑处理。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7e8f9a0b1c2"
down_revision: str | None = "c6d7e8f9a0b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "settlement_fetch_jobs"
_COLUMN = "ctp_session_profile"


def _table_exists(bind: sa.engine.Connection) -> bool:
    return (
        bind.execute(sa.text("SELECT to_regclass('settlement_fetch_jobs')")).scalar()
        is not None
    )


def _column_exists(bind: sa.engine.Connection, name: str) -> bool:
    return bool(
        bind.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = :table AND column_name = :column"
            ),
            {"table": _TABLE, "column": name},
        ).scalar()
    )


def upgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    if not _column_exists(bind, _COLUMN):
        op.add_column(
            _TABLE,
            sa.Column(
                _COLUMN,
                sa.String(length=16),
                nullable=False,
                server_default="STANDARD",
            ),
        )
    # 已有行按账号当前 profile 回填；找不到账号/为空的行保留默认 STANDARD。
    # 只接受三档合法值，避免把历史异常值写进窗口归属列。
    op.execute(
        f"""
        UPDATE {_TABLE} AS j
        SET {_COLUMN} = a.ctp_session_profile
        FROM trade_accounts AS a
        WHERE a.id = j.account_id
          AND a.ctp_session_profile IN ('STANDARD', 'SIMNOW_7X24', 'DAY_ONLY')
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    if _column_exists(bind, _COLUMN):
        op.drop_column(_TABLE, _COLUMN)
