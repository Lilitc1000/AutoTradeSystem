"""B-015：移除 SHADOW/PAUSED 实例模式，历史数据归一为 SIM

Revision ID: b015c1d2e3f4
Revises: b014c7d8e9f0
Create Date: 2026-11-08

背景：用户入口删除 SHADOW，实例模式收敛为 SIM/LIVE（用户实例）与
BACKTEST（仅回测内部使用，不写入用户实例）。``StrategyInstance.mode`` 的
Python 默认值已在 models 中改为 ``SIM``；本迁移同步 DB server_default，
并把历史行归一：

- ``SHADOW`` → ``SIM``（生产当前 0 行；遗留影子实例按仿真实例处理）；
- ``PAUSED`` → ``SIM``（代码中无任何引用；mode 不是 status，无法映射为
  STOPPED，实例是否运行仍由独立的 ``status`` 列控制）；
- 上述匹配不区分大小写（历史数据可能由旧脚本/手工写入小写），
  统一用 ``upper(mode)`` 归一，避免混合大小写行逃过回填。

downgrade 不回写数据：迁移后无法区分「原生 SIM」与「由 SHADOW/PAUSED
归一而来的 SIM」，回写会把真实 SIM 实例错误降级为 SHADOW（语义丢失）。
SIM 在旧枚举中仍是合法值，因此保持数据原样即不丢数据；只恢复
server_default 为旧值。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b015c1d2e3f4"
down_revision: str | None = "b014c7d8e9f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "strategy_instances",
        "mode",
        existing_type=sa.String(length=16),
        existing_nullable=False,
        server_default="SIM",
    )
    # SHADOW/PAUSED 已不是合法模式；大小写都归一为 SIM，避免旧行被新代码拒绝。
    op.execute(
        """
        UPDATE strategy_instances
        SET mode = 'SIM'
        WHERE upper(mode) IN ('SHADOW', 'PAUSED')
        """
    )


def downgrade() -> None:
    # 不回写 mode：无法区分原生 SIM 与归一后的历史行，回写会篡改真实语义。
    # SIM 在旧枚举中合法，数据保持原样不丢失。
    op.alter_column(
        "strategy_instances",
        "mode",
        existing_type=sa.String(length=16),
        existing_nullable=False,
        server_default="SHADOW",
    )
