"""策略状态事件严重度收口为 CRITICAL。

Revision ID: e8f9a0b1c2d4
Revises: d7e8f9a0b1c2
Create Date: 2026-12-10

背景：全库风险严重度统一为 ``RiskSeverity.CRITICAL/HIGH/MEDIUM/LOW/INFO``；
``strategy_state_events.severity`` 的合法值同步为 ``INFO/WARNING/ERROR/CRITICAL``。

upgrade：
1. 先 drop 旧 CHECK（兼容 ORM ``create_all`` 的命名约定前缀名）；
2. 把历史 ``P0`` 行改写为 ``CRITICAL``；
3. 重建 CHECK 为 ``INFO/WARNING/ERROR/CRITICAL``。

downgrade 可逆：drop 新 CHECK → 把 ``CRITICAL`` 改写回 ``P0`` → 恢复旧 CHECK。
注意回退会把升级后新写入的 ``CRITICAL`` 事件一并映射为 ``P0``，这是恢复到旧
合法值域的唯一无损映射（不删除任何行）。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "e8f9a0b1c2d4"
down_revision: str | None = "d7e8f9a0b1c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "strategy_state_events"
_CONSTRAINT = "ck_strategy_state_events_severity"
# ``Base.metadata.create_all`` 会按命名约定再加一层 table 前缀；测试库可能
# 同时存在两种名字。迁移对两者都做 IF EXISTS 清理，再建规范名。
_LEGACY_CONSTRAINTS = (
    _CONSTRAINT,
    "ck_strategy_state_events_ck_strategy_state_events_severity",
)
_OLD_VALUES = "('INFO','WARNING','ERROR','P0')"
_NEW_VALUES = "('INFO','WARNING','ERROR','CRITICAL')"


def _drop_constraints() -> None:
    for name in _LEGACY_CONSTRAINTS:
        op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {name}")


def _set_allowed_values(values: str) -> None:
    _drop_constraints()
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        f"severity IN {values}",
    )


def upgrade() -> None:
    _drop_constraints()
    op.execute(
        f"UPDATE {_TABLE} SET severity = 'CRITICAL' WHERE severity = 'P0'"
    )
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        f"severity IN {_NEW_VALUES}",
    )


def downgrade() -> None:
    _drop_constraints()
    op.execute(
        f"UPDATE {_TABLE} SET severity = 'P0' WHERE severity = 'CRITICAL'"
    )
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        f"severity IN {_OLD_VALUES}",
    )
