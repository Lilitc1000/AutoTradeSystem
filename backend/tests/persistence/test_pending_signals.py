"""strategy_pending_signals 约束与 instruments.gap_limits（真实 PG）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Instrument,
    StrategyPendingSignal,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 1, 5, 14, 45)


def _pending(
    signal_id: str,
    *,
    direction: str = "LONG",
    status: str = "PENDING",
    contract: str = "rb2510",
) -> StrategyPendingSignal:
    return StrategyPendingSignal(
        pending_id=f"pnd-{signal_id}",
        instance_id="si-pending",
        signal_id=signal_id,
        signal_reason="entry",
        symbol="rb",
        contract=contract,
        interval_minutes=15,
        direction=direction,
        intent_hint="OPEN",
        signal_ts=NOW,
        signal_bar_close=Decimal("3500"),
        atr14_at_signal=Decimal("20"),
        gap_atr_mult=Decimal("1"),
        gap_pct=Decimal("0.005"),
        status=status,
        expires_at=NOW + timedelta(days=10),
    )


async def test_signal_id_is_unique(db: Database) -> None:
    async with db.session() as session:
        session.add(_pending("sig-1"))
    with pytest.raises(IntegrityError):
        async with db.session() as session:
            session.add(_pending("sig-1", direction="SHORT"))


async def test_active_intent_unique_per_contract_direction(db: Database) -> None:
    async with db.session() as session:
        session.add(_pending("sig-1"))
    with pytest.raises(IntegrityError):
        async with db.session() as session:
            session.add(_pending("sig-2"))
    # 反向意图是独立记录（唯一索引含 direction；6c 才做反向替代）。
    async with db.session() as session:
        session.add(_pending("sig-3", direction="SHORT"))


async def test_terminal_status_frees_active_slot(db: Database) -> None:
    async with db.session() as session:
        session.add(_pending("sig-1", status="EXECUTED"))
    async with db.session() as session:
        session.add(_pending("sig-2"))
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(StrategyPendingSignal).order_by(StrategyPendingSignal.id)
                )
            )
            .scalars()
            .all()
        )
    assert [row.signal_id for row in rows] == ["sig-1", "sig-2"]


async def test_instrument_gap_limits_roundtrip(db: Database) -> None:
    async with db.session() as session:
        session.add(
            Instrument(
                symbol="rb",
                contract="rb2510",
                exchange="SHFE",
                multiplier=Decimal("10"),
                tick_size=Decimal("1"),
                margin_rate=Decimal("0.12"),
                gap_limits={"atr_mult": "1.5", "pct": "0.008"},
            )
        )
    async with db.session() as session:
        row = (
            await session.execute(select(Instrument).where(Instrument.symbol == "rb"))
        ).scalar_one()
        assert row.gap_limits == {"atr_mult": "1.5", "pct": "0.008"}
