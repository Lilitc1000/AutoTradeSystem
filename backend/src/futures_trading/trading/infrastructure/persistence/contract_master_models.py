"""权威合约主数据 ORM 模型（Trade Guard 挂牌/到期/涨跌停校验）。

独立成文件以控制 ``models.py`` 行数；表结构/索引与迁移
``a4b5c6d7e8f9_contract_masters.py`` 对齐。仅 SQLAlchemy 映射，无业务规则：

- ``contract_masters`` 按 ``(symbol, contract)`` 唯一存一份合并后的合约主数据；
- ``source`` 记录贡献来源（``CTP`` / ``TQ`` / ``CTP+TQ`` / 测试种子）；
- ``source_ts`` 为最近一次来源采集时间，``updated_at`` 为本地写入时间；
- ``raw`` 保存各来源最近原始载荷摘要（派生审计，可空）；
- ``open_*`` 为 TQ 提供的开仓限额日参数（CTP 不提供，CTP 合并时不清空）；
- ``last_seen_ctp_at`` / ``last_seen_tq_at`` 记录最近成功刷新/同步可见时间，
  ``tq_absent_count`` 记录连续 TQ 成功同步未返回次数（仅观测；不改变生命周期/交易状态）。

CTP 是生命周期/日期权威源，TQ 补充涨跌停/开仓限额等日参数；合并规则在
``application/execution/contract_master.py``，不在此模型层。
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
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ContractMaster(Base):
    """合约挂牌/到期/交易参数主数据（按品种+合约唯一）。"""

    __tablename__ = "contract_masters"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    tick_size: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    multiplier: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    open_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    expire_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    life_phase: Mapped[str | None] = mapped_column(String(16), nullable=True)
    is_trading: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    upper_limit: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    lower_limit: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    max_limit_order_volume: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_limit_order_volume: Mapped[int | None] = mapped_column(Integer, nullable=True)
    open_limit: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), nullable=True)
    open_max_limit_order_volume: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), nullable=True)
    open_min_limit_order_volume: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), nullable=True)
    open_max_market_order_volume: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), nullable=True)
    open_min_market_order_volume: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), nullable=True)
    margin_rate: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True)
    last_seen_ctp_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_tq_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tq_absent_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="TQ")
    source_ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )
    raw: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        UniqueConstraint("symbol", "contract", name="uq_contract_masters_symbol_contract"),
        CheckConstraint("tick_size IS NULL OR tick_size > 0", name="tick_size"),
        CheckConstraint("multiplier IS NULL OR multiplier > 0", name="multiplier"),
        Index("ix_contract_masters_contract", "contract"),
        Index("ix_contract_masters_symbol_trading", "symbol", "is_trading", "expire_date"),
    )
