"""F80-D：ctp_session_profile 增加 DAY_ONLY（工作日日盘、无夜盘）。

Revision ID: c6d7e8f9a0b1
Revises: e9f0a1b2c3d4
Create Date: 2026-11-26

背景：结算单自动拉取需要按账号 profile 派生窗口。仅日盘服务的账号
（无夜盘）必须与 STANDARD / SIMNOW_7X24 区分，否则 18:30 主窗口会为它
创建永远无法 claim 的死 job。

本迁移只重建 ``trade_accounts_ctp_session_profile`` CHECK，把合法值从
两值扩到三值；**不改任何账号值**，不按账号名/前置地址猜测 profile。

downgrade 纪律：若存在 ``DAY_ONLY`` 账号，降级会因 CHECK 不兼容而失败；
这里显式统计并 fail-closed 拒绝，避免静默改写成 STANDARD 丢失用户配置。
空集或仅 STANDARD / SIMNOW_7X24 时恢复两值约束，数据原样保留。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c6d7e8f9a0b1"
down_revision: str | None = "e9f0a1b2c3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "trade_accounts"
_CONSTRAINT = "ck_trade_accounts_ctp_session_profile"
# ``Base.metadata.create_all`` 会按命名约定再加一层 table 前缀；测试库可能
# 同时存在两种名字。迁移对两者都做 IF EXISTS 清理，再建规范名。
_LEGACY_CONSTRAINTS = (
    _CONSTRAINT,
    "ck_trade_accounts_ck_trade_accounts_ctp_session_profile",
)
_COLUMN = "ctp_session_profile"
_OLD_VALUES = "('STANDARD','SIMNOW_7X24')"
_NEW_VALUES = "('STANDARD','SIMNOW_7X24','DAY_ONLY')"


def _set_allowed_values(values: str) -> None:
    for name in _LEGACY_CONSTRAINTS:
        op.execute(f'ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {name}')
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        f"{_COLUMN} IN {values}",
    )


def upgrade() -> None:
    _set_allowed_values(_NEW_VALUES)


def downgrade() -> None:
    bind = op.get_bind()
    day_only = int(
        bind.execute(
            sa.text(
                f"SELECT count(*) FROM {_TABLE} "
                f"WHERE {_COLUMN} = 'DAY_ONLY'"
            )
        ).scalar_one()
    )
    if day_only:
        raise RuntimeError(
            "存在 DAY_ONLY 账号，拒绝降级 ctp_session_profile 约束："
            "请先把这些账号显式改为 STANDARD/SIMNOW_7X24（不自动改写配置）"
        )
    _set_allowed_values(_OLD_VALUES)
