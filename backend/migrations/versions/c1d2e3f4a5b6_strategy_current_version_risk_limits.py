"""策略当前版本指针与实例风控配置列（W12-C1-0）

Revision ID: c1d2e3f4a5b6
Revises: c0a1b2c3d4e5
Create Date: 2026-11-10

W12-C1 的前置 migration（B1 §8.1.7 / §8.3.1）：

- ``strategies.current_version``：策略的“默认版本指针”，供 C19 回测在未显式
  指定版本时取当前版本；回填为每个策略现有 ``MAX(version)``（与
  ``add_version`` 历史上“最新版本即当前”的行为一致）。只加列/回填，
  不暴露 C2 的版本切换 UI/端点。
- ``strategy_instances.risk_limits``：R-10 策略级保证金风控的启动冻结配置。
  **不回填**：历史实例没有风控快照，按 C2 设计在启动时重新冻结；不能把
  “无配置”误判为“无上限”。

downgrade 纪律（backend.md 改造纪律 / F-108）：
``risk_limits`` 是风控配置快照，存在非 NULL 行时拒绝降级并列出明细，
避免静默丢失风控生效值；``current_version`` 可由 ``MAX(version)`` 重建，
允许随列删除。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c1d2e3f4a5b6"
down_revision: str | None = "c0a1b2c3d4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "strategies",
        sa.Column("current_version", sa.Integer(), nullable=True),
    )
    # 回填：每个策略取现有最大版本号。空版本策略保持 NULL，
    # C19 读取时再回退到 MAX(version)，不伪造版本 1。
    op.execute(
        """
        UPDATE strategies AS s
        SET current_version = v.max_version
        FROM (
            SELECT strategy_pk, MAX(version) AS max_version
            FROM strategy_versions
            GROUP BY strategy_pk
        ) AS v
        WHERE s.id = v.strategy_pk
        """
    )
    op.add_column(
        "strategy_instances",
        sa.Column(
            "risk_limits", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
    )
    # 不回填 risk_limits：历史实例无风控快照，避免把“未配置”写成“无限额”。


def downgrade() -> None:
    op.execute(
        """
        DO $$
        DECLARE configured_count bigint;
        DECLARE configured_rows text;
        BEGIN
            SELECT count(*) INTO configured_count
            FROM strategy_instances
            WHERE risk_limits IS NOT NULL;
            IF configured_count > 0 THEN
                SELECT string_agg(instance_id, ', ' ORDER BY instance_id)
                INTO configured_rows
                FROM (
                    SELECT instance_id
                    FROM strategy_instances
                    WHERE risk_limits IS NOT NULL
                    ORDER BY instance_id
                    LIMIT 20
                ) AS configured;
                RAISE EXCEPTION
                    '无法回滚 c1d2e3f4a5b6：存在 % 行实例风控配置（%），请先确认并清理后再降级',
                    configured_count, configured_rows;
            END IF;
        END $$;
        """
    )
    op.drop_column("strategy_instances", "risk_limits")
    op.drop_column("strategies", "current_version")
