"""结算单原文与结构化板块表 settlement_documents（Wave S2-A）。

Revision ID: a2b3c4d5e6f7
Revises: e4f5a6b7c8d9
Create Date: 2026-11-24

additive 迁移：只新增独立表、约束与索引，不改 ``settlements`` 列、不回填
旧行。旧结算行没有 document 行，由详情接口推导 ``legacy_missing``。

降级纪律（INV-S2-18）：只要存在 ``raw_text`` 非空或 ``sections`` 非空的行，
``downgrade`` 必须 fail-closed 拒绝，避免静默丢失唯一原始件/结构化板块；
空表才允许删除。

可重入：测试库 ``Base.metadata.create_all`` 可能已建出本表而
``alembic_version`` 仍落后；升级按表是否存在跳过，降级同样幂等。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a2b3c4d5e6f7"
down_revision: str | None = "e4f5a6b7c8d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "settlement_documents"
_SHA_INDEX = "ix_settlement_documents_sha"


def _table_exists(bind: sa.engine.Connection) -> bool:
    return (
        bind.execute(sa.text("SELECT to_regclass('settlement_documents')")).scalar()
        is not None
    )


def _index_exists(bind: sa.engine.Connection, name: str) -> bool:
    return (
        bind.execute(
            sa.text(
                "SELECT 1 FROM pg_indexes "
                "WHERE tablename = :table AND indexname = :index"
            ),
            {"table": _TABLE, "index": name},
        ).scalar()
        is not None
    )


def upgrade() -> None:
    bind = op.get_bind()
    if _table_exists(bind):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("settlement_id", sa.Integer(), nullable=False),
        sa.Column("raw_format", sa.String(length=16), nullable=True),
        sa.Column("raw_text", sa.Text(), nullable=True),
        sa.Column("raw_sha256", sa.String(length=64), nullable=True),
        sa.Column("raw_bytes", sa.Integer(), nullable=True),
        sa.Column("sections", postgresql.JSONB(), nullable=True),
        sa.Column(
            "sections_version",
            sa.SmallInteger(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("parse_status", sa.String(length=16), nullable=False),
        sa.Column(
            "parse_warnings",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("parsed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["settlement_id"],
            ["settlements.id"],
            name="fk_settlement_documents_settlement_id_settlements",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "settlement_id", name="uq_settlement_documents_settlement_id"
        ),
        # alembic 的 op.create_table 沿用 Base 命名约定
        # ``ck_%(table_name)s_%(constraint_name)s``，最终约束名为
        # ``ck_settlement_documents_status``（与模型/create_all 一致）。
        sa.CheckConstraint(
            "parse_status IN ('parsed','partial','raw_missing','snapshot_only')",
            name="status",
        ),
    )
    op.create_index(
        _SHA_INDEX,
        _TABLE,
        ["raw_sha256"],
        unique=False,
        postgresql_where=sa.text("raw_sha256 IS NOT NULL"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    rows = bind.execute(
        sa.text(
            f"SELECT count(*) FROM {_TABLE} "
            "WHERE raw_text IS NOT NULL OR sections IS NOT NULL"
        )
    ).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError(
            f"{revision} downgrade 拒绝：{_TABLE} 存在 {rows} 行非空原文/结构化板块。"
            "删除表会丢失唯一原始件，请先人工导出/处理后再降级"
        )
    if _index_exists(bind, _SHA_INDEX):
        op.drop_index(_SHA_INDEX, table_name=_TABLE)
    op.drop_table(_TABLE)
