"""合约主数据可见性/到期字段（last_seen_ctp_at/last_seen_tq_at/tq_absent_count）。

Revision ID: c6d7e8f9a0b2
Revises: b5c6d7e8f9a0
Create Date: 2026-12-31

- 新增 ``last_seen_ctp_at`` / ``last_seen_tq_at``（可空 timestamptz）与
  ``tq_absent_count``（NOT NULL DEFAULT 0，连续 TQ 成功同步缺席次数）；
- 旧数据回填：``source`` 含 CTP 的行 → ``last_seen_ctp_at`` 取
  ``COALESCE(source_ts, updated_at, now())``；含 TQ 的行同理回填
  ``last_seen_tq_at``；TEST/未知来源不标记为已见；
- 可重入：列已存在则跳过；回填仅补 NULL；
- downgrade 仅删除三列，其余数据保留。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c6d7e8f9a0b2"
down_revision: str | None = "b5c6d7e8f9a0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "contract_masters"
_COLUMNS = (
    ("last_seen_ctp_at", "TIMESTAMP WITH TIME ZONE"),
    ("last_seen_tq_at", "TIMESTAMP WITH TIME ZONE"),
    ("tq_absent_count", "INTEGER NOT NULL DEFAULT 0"),
)
_SEEN_COLUMNS = ("last_seen_ctp_at", "last_seen_tq_at")


def _table_exists(bind: sa.engine.Connection) -> bool:
    return bind.execute(sa.text("SELECT to_regclass(:name)"), {"name": f"public.{_TABLE}"}).scalar() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    for column, ddl in _COLUMNS:
        op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {column} {ddl}"))
    # 旧数据没有来源可见时间：按 source 标记过的来源回填最后一次来源时间。
    for column, token in (("last_seen_ctp_at", "CTP"), ("last_seen_tq_at", "TQ")):
        bind.execute(
            sa.text(
                f"UPDATE {_TABLE} SET {column} = COALESCE({column}, source_ts, updated_at, now()) "
                f"WHERE {column} IS NULL AND source LIKE :pattern"
            ),
            {"pattern": f"%{token}%"},
        )
    bind.execute(sa.text(f"UPDATE {_TABLE} SET tq_absent_count = 0 WHERE tq_absent_count IS NULL"))


def downgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    for column, _ddl in reversed(_COLUMNS):
        op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {column}"))
