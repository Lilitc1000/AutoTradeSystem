"""换月计划异常标记与盘前触发来源。

Revision ID: d9e0f1a2b3c4
Revises: b0c1d2e3f4a5
Create Date: 2026-12-26

- ``roll_plans.abnormal_reason``：盘前漏检后 16:30 补检、或首段后补检的异常标记；
  正常盘前计划为空。
- ``trigger_source`` 约束增加 ``live_preopen``（盘前主力检测）。
- 迁移用例会在 head 模板库上 stamp 回旧 revision 重放；DDL 使用 IF NOT EXISTS /
  IF EXISTS 保持可重放（与 b0c1 模板移除迁移同口径）。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d9e0f1a2b3c4"
down_revision: str | None = "b0c1d2e3f4a5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _constraint_name() -> str:
    # 表级 CheckConstraint(name="trigger_source") 经 naming convention 落为 ck_roll_plans_trigger_source。
    return "ck_roll_plans_trigger_source"


def upgrade() -> None:
    op.execute("ALTER TABLE roll_plans ADD COLUMN IF NOT EXISTS abnormal_reason VARCHAR(64)")
    op.execute(f"ALTER TABLE roll_plans DROP CONSTRAINT IF EXISTS {_constraint_name()}")
    op.create_check_constraint(
        "trigger_source",
        "roll_plans",
        "trigger_source IN ('validated_event', 'manual', 'backtest', 'live_preopen')",
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE roll_plans DROP CONSTRAINT IF EXISTS {_constraint_name()}")
    op.create_check_constraint(
        "trigger_source",
        "roll_plans",
        "trigger_source IN ('validated_event', 'manual', 'backtest')",
    )
    op.execute("ALTER TABLE roll_plans DROP COLUMN IF EXISTS abnormal_reason")
