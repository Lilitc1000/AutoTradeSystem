"""``CostProfileReadPort`` 的 settlement 实现（G-08-G）。

U-13：risk_protection 的保证金估算需要按交易日解析品种成本配置，但不得
select ``InstrumentCostProfile`` ORM、也不得 import ``cost_profile_service``。
本实现原样保留迁移前的版本解析与坏行校验：

- ``effective_from <= trade_date`` 取每品种最新版本；
- 缺任一品种 → fail-closed（不回退 registry 近似值/交易所默认猜测）；
- 坏行走既有 ``row_to_profile`` 严格转换，错误信息与迁移前一致。
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.risk_ports import (
    CostProfileReadPort,
    CostProfileSnapshot,
    CostProfileUnavailable,
)
from ...infrastructure.persistence.models import InstrumentCostProfile
from .cost_profile import CostProfileError, row_to_profile


class SettlementCostProfileReadPort(CostProfileReadPort):
    """复用 settlement 成本配置版本解析的只读端口实现。"""

    async def effective_profiles(
        self,
        session: AsyncSession,
        symbols: Collection[str],
        trade_date: date,
    ) -> Sequence[CostProfileSnapshot]:
        """返回 ``symbols`` 在 ``trade_date`` 的当日版本；缺任一即失败。"""
        wanted = set(symbols)
        if not wanted:
            raise CostProfileUnavailable("委托品种缺失")
        rows = list(
            (
                await session.execute(
                    select(InstrumentCostProfile)
                    .where(
                        InstrumentCostProfile.symbol.in_(sorted(wanted)),
                        InstrumentCostProfile.effective_from <= trade_date,
                    )
                    .order_by(
                        InstrumentCostProfile.symbol,
                        InstrumentCostProfile.effective_from,
                    )
                )
            ).scalars()
        )
        latest: dict[str, InstrumentCostProfile] = {}
        for row in rows:
            latest[row.symbol] = row
        missing = sorted(wanted - latest.keys())
        if missing:
            raise CostProfileUnavailable(
                f"品种 {', '.join(missing)} 缺少 {trade_date} 适用的成本配置"
                "（COST_PROFILE_NOT_FOUND，已拒绝报单）"
            )
        snapshots: list[CostProfileSnapshot] = []
        for symbol in sorted(latest):
            try:
                profile = row_to_profile(latest[symbol])
            except CostProfileError as exc:
                raise CostProfileUnavailable(
                    f"品种 {symbol} 成本配置非法（{exc.code}）：{exc.message}"
                ) from exc
            snapshots.append(CostProfileSnapshot(profile=profile))
        return tuple(snapshots)


__all__ = ["SettlementCostProfileReadPort"]
