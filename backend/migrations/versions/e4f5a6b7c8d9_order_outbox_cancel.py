"""order_outbox 扩展：撤单指令与客户端请求幂等列（O4-A）。

Revision ID: e4f5a6b7c8d9
Revises: d3e4f5a6b7c8
Create Date: 2026-11-23

只加列/约束/索引，不改既有行：历史行 ``command_type`` 由默认值回到
``ORDER``、``target_order_id NULL``，满足新 CHECK。字段口径见
``docs/agents/order-outbox-design.md`` §23.2。

- ``command_type``：ORDER/CANCEL 判别位；
- ``target_order_id``：CANCEL 的目标订单，必须非空；ORDER 必须为空；
- ``client_request_id``：O4-B 预留，非空时全局唯一（本批不暴露 API 字段）；
- ``uq_order_outbox_cancel_active``：同一订单最多一个在途撤单
  （PENDING/CLAIMED/PUBLISHED），终态后允许新行重试。

降级纪律：存在 CANCEL 行或非空 ``client_request_id`` 时 fail-closed 拒绝，
删除列会丢失撤单/幂等证据；空数据才删索引/列。

可重入：测试库 ``Base.metadata.create_all`` 可能已建出新列/约束/索引而
``alembic_version`` 仍落后；本迁移按 schema 是否已存在逐项跳过，避免
``stamp 旧版本 → upgrade head`` 时 DuplicateColumn/DuplicateObject。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e4f5a6b7c8d9"
down_revision: str | None = "d3e4f5a6b7c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "order_outbox"
_CANCEL_ACTIVE_INDEX = "uq_order_outbox_cancel_active"
_TARGET_INDEX = "ix_order_outbox_target_order"
_CLIENT_REQUEST_INDEX = "uq_order_outbox_client_request"


def _table_exists(bind: sa.engine.Connection) -> bool:
    return (
        bind.execute(sa.text("SELECT to_regclass('order_outbox')")).scalar()
        is not None
    )


def _column_exists(bind: sa.engine.Connection, column: str) -> bool:
    return (
        bind.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = :table AND column_name = :column"
            ),
            {"table": _TABLE, "column": column},
        ).scalar()
        is not None
    )


def _constraint_exists(bind: sa.engine.Connection, name: str) -> bool:
    return (
        bind.execute(
            sa.text(
                "SELECT 1 FROM pg_constraint "
                "WHERE conrelid = CAST(:table AS regclass) AND conname = :name"
            ),
            {"table": _TABLE, "name": name},
        ).scalar()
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
    if not _table_exists(bind):
        # 表缺失说明迁移链断了（d3e4 建表迁移被跳过或库被手工改坏）；
        # 静默 return 会让 alembic_version 前进而 schema 缺席，后续所有写入
        # 在运行期才炸。这里必须 fail-closed，operator 需先修复建表迁移。
        raise RuntimeError(
            "e4f5a6b7c8d9 upgrade 拒绝：order_outbox 表不存在，"
            "迁移链不完整（应先在 d3e4f5a6b7c8 建表）"
        )
    if not _column_exists(bind, "command_type"):
        op.add_column(
            _TABLE,
            sa.Column(
                "command_type",
                sa.String(length=16),
                nullable=False,
                server_default="ORDER",
            ),
        )
    if not _column_exists(bind, "target_order_id"):
        op.add_column(
            _TABLE, sa.Column("target_order_id", sa.String(length=64), nullable=True)
        )
    if not _column_exists(bind, "client_request_id"):
        op.add_column(
            _TABLE, sa.Column("client_request_id", sa.String(length=64), nullable=True)
        )

    # 约束名走 models 的命名约定（ck_<table>_<name>）：这里传裸名，
    # 全名用于存在性检查与降级删除。
    if not _constraint_exists(bind, "ck_order_outbox_command_type"):
        op.create_check_constraint(
            "command_type",
            _TABLE,
            "command_type IN ('ORDER', 'CANCEL')",
        )
    if not _constraint_exists(bind, "ck_order_outbox_cancel_target"):
        op.create_check_constraint(
            "cancel_target",
            _TABLE,
            "(command_type = 'ORDER' AND target_order_id IS NULL) OR "
            "(command_type = 'CANCEL' AND target_order_id IS NOT NULL)",
        )

    if not _index_exists(bind, _CANCEL_ACTIVE_INDEX):
        op.create_index(
            _CANCEL_ACTIVE_INDEX,
            _TABLE,
            ["target_order_id"],
            unique=True,
            postgresql_where=sa.text(
                "command_type = 'CANCEL' AND status IN ('PENDING','CLAIMED','PUBLISHED')"
            ),
        )
    if not _index_exists(bind, _TARGET_INDEX):
        op.create_index(
            _TARGET_INDEX,
            _TABLE,
            ["target_order_id", "created_at"],
            unique=False,
            postgresql_where=sa.text("target_order_id IS NOT NULL"),
        )
    if not _index_exists(bind, _CLIENT_REQUEST_INDEX):
        op.create_index(
            _CLIENT_REQUEST_INDEX,
            _TABLE,
            ["client_request_id"],
            unique=True,
            postgresql_where=sa.text("client_request_id IS NOT NULL"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    if _column_exists(bind, "command_type"):
        cancel_rows = bind.execute(
            sa.text(f"SELECT count(*) FROM {_TABLE} WHERE command_type = 'CANCEL'")
        ).scalar_one()
        if int(cancel_rows or 0) > 0:
            raise RuntimeError(
                "e4f5a6b7c8d9 downgrade 拒绝：order_outbox 存在 CANCEL 行"
                f"（{cancel_rows} 行）。删除 command_type/target_order_id 会丢失"
                "撤单指令证据，请先人工处理/导出后再降级"
            )
    if _column_exists(bind, "client_request_id"):
        client_rows = bind.execute(
            sa.text(
                f"SELECT count(*) FROM {_TABLE} WHERE client_request_id IS NOT NULL"
            )
        ).scalar_one()
        if int(client_rows or 0) > 0:
            raise RuntimeError(
                "e4f5a6b7c8d9 downgrade 拒绝：order_outbox 存在非空"
                f" client_request_id（{client_rows} 行）。删除列会丢失客户端幂等证据"
            )

    for index in (_CLIENT_REQUEST_INDEX, _TARGET_INDEX, _CANCEL_ACTIVE_INDEX):
        if _index_exists(bind, index):
            op.drop_index(index, table_name=_TABLE)
    for constraint, full_name in (
        ("cancel_target", "ck_order_outbox_cancel_target"),
        ("command_type", "ck_order_outbox_command_type"),
    ):
        if _constraint_exists(bind, full_name):
            op.drop_constraint(constraint, _TABLE, type_="check")
    for column in ("client_request_id", "target_order_id", "command_type"):
        if _column_exists(bind, column):
            op.drop_column(_TABLE, column)
