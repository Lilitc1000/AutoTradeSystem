"""Trade Guard ORM 模型（``models`` 模块底部 re-export/注册）。

独立成文件以控制 ``models.py`` 行数；表结构/约束与迁移
``e1a2b3c4d5e6_trade_guard.py`` 对齐。仅 SQLAlchemy 映射，无业务规则：

- ``account_trade_guards``：账号级 1:1 保护配置（阈值 + 程序化实盘确认）；
- ``trade_controls``：全局/账号持久化控制状态（``GLOBAL`` / ``ACCOUNT:<id>``）；
- ``trade_order_attempts``：真实报单/撤单尝试计数表（PENDING/SUBMITTED/UNKNOWN）。

计数表只由 Trade Guard 在真实出口前写入，用于无法从 orders 表
（追价多轮、撤单、非订单占位）补出的报撤单计数与审计。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


def _utc_now() -> datetime:
    return datetime.now(UTC)


class AccountTradeGuard(Base):
    """账号级交易保护配置（1:1，缺行按默认值）。"""

    __tablename__ = "account_trade_guards"

    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("trade_accounts.id", ondelete="CASCADE"),
        primary_key=True,
    )
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    programmatic_approved: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    approval_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class TradeControl(Base):
    """持久化交易保护控制状态；有效模式取全局/账号较严者，缺行=ACTIVE。"""

    __tablename__ = "trade_controls"

    scope_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE", server_default="ACTIVE")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    __table_args__ = (
        CheckConstraint("mode IN ('ACTIVE','SUSPEND_OPEN','HALT_ALL')", name="mode"),
        CheckConstraint("version >= 1", name="version"),
    )


class TradeOrderAttempt(Base):
    """真实提交/撤单尝试（含 PENDING/SUBMITTED/UNKNOWN；未知保守计数）。"""

    __tablename__ = "trade_order_attempts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # 幂等尝试键：订单=ORDER:{idempotency_key/显式 attempt_key}；撤单=CANCEL:{源幂等键}。
    # 重放/重投命中同一 attempt_id 时不新增计数（订单在 adapter 前被拒绝）。
    attempt_id: Mapped[str] = mapped_column(String(160), nullable=False)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING", server_default="PENDING")
    trading_day: Mapped[date] = mapped_column(Date, nullable=False)
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )
    contract: Mapped[str | None] = mapped_column(String(32), nullable=True)
    symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    exchange: Mapped[str | None] = mapped_column(String(16), nullable=True)
    direction: Mapped[str | None] = mapped_column(String(8), nullable=True)
    offset: Mapped[str | None] = mapped_column(String(16), nullable=True)
    price_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), nullable=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    instance_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))

    __table_args__ = (
        UniqueConstraint("attempt_id", name="uq_trade_order_attempts_attempt_id"),
        CheckConstraint("action IN ('ORDER','CANCEL')", name="action"),
        CheckConstraint("status IN ('PENDING','SUBMITTED','UNKNOWN')", name="status"),
        CheckConstraint("quantity IS NULL OR quantity > 0", name="quantity"),
        Index("ix_trade_order_attempts_account_submitted", "account_id", "submitted_at"),
        Index("ix_trade_order_attempts_account_day_action", "account_id", "trading_day", "action"),
        Index("ix_trade_order_attempts_dup", "account_id", "action", "contract", "submitted_at"),
    )


class TradeGuardEventAck(Base):
    """交易保护风险事件已读状态（按登录用户 + 账号持久化）。

    派生读状态：只插入/查询本表，不更新 append-only 的 ``risk_events`` 行；
    删除父行（用户/风险事件/账号）时 CASCADE 清理本表。
    """

    __tablename__ = "trade_guard_event_acks"

    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("web_users.id", ondelete="CASCADE"), primary_key=True)
    risk_event_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("risk_events.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("trade_accounts.id", ondelete="CASCADE"), nullable=False
    )
    acknowledged_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )

    __table_args__ = (Index("ix_trade_guard_event_acks_user_account", "user_id", "account_id"),)
