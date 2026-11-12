"""人工平仓任务执行器支撑（F-10 / F10-B）

Revision ID: b7c8d9e0f1a2
Revises: f10a2b3c4d5e
Create Date: 2026-11-12

只做 additive 变更，无数据回填、不改既有列语义：

1. ``manual_close_tasks.requested_offset``：F10-A 建表漏存用户原始 offset
   （CLOSE / CLOSE_TODAY / CLOSE_YESTERDAY）。执行器必须在快照不可用时按
   显式桶规划，不能从 legs 反推，也不能依赖 ``audit_log``。已有行默认
   ``CLOSE``（F10-A 未上线，仅开发/测试库可能有数据）。
2. ``uq_manual_close_attempts_leg_unresolved``：同一 leg 最多一个未决
   attempt（PUBLISHING/SUBMITTED/UNKNOWN），把 INV-F10-05 落成 DB 约束；
   ``PARTIAL`` 是已解析的部分成交态，不参与未决互斥。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7c8d9e0f1a2"
down_revision: str | None = "f10a2b3c4d5e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "manual_close_tasks",
        sa.Column(
            "requested_offset",
            sa.String(length=16),
            nullable=False,
            server_default="CLOSE",
        ),
    )
    op.create_index(
        "uq_manual_close_attempts_leg_unresolved",
        "manual_close_attempts",
        ["leg_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('PUBLISHING','SUBMITTED','UNKNOWN')"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_manual_close_attempts_leg_unresolved",
        table_name="manual_close_attempts",
    )
    op.drop_column("manual_close_tasks", "requested_offset")
