"""B-014 / Wave A1-7a：trade_accounts 显式账号环境

Revision ID: b014c7d8e9f0
Revises: e2f3a4b5c6d7
Create Date: 2026-11-08

背景（docs/features/wave-a1-high-risk-design.md §2A）：
手动单出口要按目标账号的显式环境决定是否要求 ``live_enabled``。账号环境
是三态（LIVE/SIM/UNKNOWN），不能用布尔 ``is_live`` 表达「未分类」；
默认 UNKNOWN，出口按 LIVE fail-closed（INV-87-11）。

回填只处理用户已确认的 SimNow 账号 318/331（D-87-7=A）。``broker_id='9999'``
仅作为一次性保守分类条件，运行期不参与任何判定（D-87-9=A）；其余行保持
UNKNOWN，禁止按 md_front/trade_front 自动归类。

downgrade 采用 fail-closed（F-108）：存在 ``environment <> 'UNKNOWN'`` 的已分类
账号时中止 downgrade，并在错误信息中列出明细；必须先由人工导出/确认后把
这些行显式改回 UNKNOWN 才能降级。全部 UNKNOWN 时才删除列，并写一条
``account.environment_downgrade`` 审计（无分类数据丢失）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b014c7d8e9f0"
down_revision: str | None = "e2f3a4b5c6d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# D-87-7=A：用户已确认 318/331 为 SimNow 仿真账号。
SIM_ACCOUNT_IDS = (318, 331)


def upgrade() -> None:
    op.add_column(
        "trade_accounts",
        sa.Column(
            "environment",
            sa.String(length=8),
            nullable=False,
            server_default="UNKNOWN",
        ),
    )
    op.create_check_constraint(
        "ck_trade_accounts_environment",
        "trade_accounts",
        "environment IN ('LIVE','SIM','UNKNOWN')",
    )
    # 幂等回填：仅把用户确认的 SimNow 行从 UNKNOWN 改为 SIM。
    ids = ", ".join(str(int(account_id)) for account_id in SIM_ACCOUNT_IDS)
    op.execute(
        f"""
        UPDATE trade_accounts
        SET environment = 'SIM'
        WHERE environment = 'UNKNOWN'
          AND id IN ({ids})
          AND broker_id = '9999'
        """
    )


def downgrade() -> None:
    # F-108 / backend.md：删除环境分类列前有已分类数据必须 fail-closed，
    # 不允许用「导出 ids 后继续 drop」静默丢失归属；错误信息给出明细供人工处理。
    op.execute(
        """
        DO $$
        DECLARE classified_count bigint;
        DECLARE classified_rows text;
        BEGIN
            SELECT count(*) INTO classified_count
            FROM trade_accounts
            WHERE environment <> 'UNKNOWN';
            IF classified_count > 0 THEN
                SELECT string_agg(id || ':' || environment, ', ' ORDER BY id)
                INTO classified_rows
                FROM (
                    SELECT id, environment
                    FROM trade_accounts
                    WHERE environment <> 'UNKNOWN'
                    ORDER BY id
                    LIMIT 20
                ) AS classified;
                RAISE EXCEPTION
                    '无法回滚 b014c7d8e9f0：存在 % 行已分类账号（%），请先导出并确认后将 environment 改回 UNKNOWN',
                    classified_count, classified_rows;
            END IF;
        END $$;
        """
    )
    # 全 UNKNOWN 才允许降级：记录本次降级动作（无分类数据丢失）。
    op.execute(
        """
        INSERT INTO audit_log (action, actor, detail, created_at)
        VALUES (
            'account.environment_downgrade',
            'alembic',
            jsonb_build_object('classified_count', 0),
            now()
        )
        """
    )
    op.drop_constraint(
        "ck_trade_accounts_environment", "trade_accounts", type_="check"
    )
    op.drop_column("trade_accounts", "environment")
