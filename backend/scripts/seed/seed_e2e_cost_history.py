"""E2E 历史成本配置补种（仅测试库）：为缺早期成本版本的品种补一条 2015-01-01 快照。

背景：迁移 ``a9b8c7d6e5f4`` 的 seed 成本版本从 2020-01-01 起；而内置日线回测默认
从本地 bars 起点（rb 为 2015）开始，``build_backtest_cost_model`` 按起始日 fail-closed，
隔离 E2E 会因“缺 2015 成本配置”得到 FAILED。生产/真实 lane 由真实成本数据源提供，
本脚本只用于隔离 `autotrade_test`，复制该品种最早一行作为历史占位，不改业务代码。

幂等：已有 ``effective_from <= 2015-01-01`` 行的品种跳过。
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import date
from pathlib import Path

from sqlalchemy import select

_BACKEND_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_BACKEND_DIR))
sys.path.insert(0, str(_BACKEND_DIR / "src"))

from futures_trading.common.settings import settings  # noqa: E402 - 注入 sys.path 后导入全局设置，脚本入口先改路径再导入
from futures_trading.trading.infrastructure.persistence.database import database  # noqa: E402 - 注入 sys.path 后导入数据库单例，脚本入口先改路径再导入
from futures_trading.trading.infrastructure.persistence.models import (  # noqa: E402 - 注入 sys.path 后导入成本模型，脚本入口先改路径再导入
    InstrumentCostProfile,
)
from scripts.seed.seed_e2e_user import validate_database_allowed  # noqa: E402 - 注入 sys.path 后导入播种守卫，脚本入口先改路径再导入

BACKFILL_FROM = date(2015, 1, 1)


async def main() -> None:
    validate_database_allowed(settings.database_url, os.environ.get("E2E_ALLOW_DB"))
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(InstrumentCostProfile).order_by(
                        InstrumentCostProfile.symbol,
                        InstrumentCostProfile.effective_from,
                    )
                )
            )
            .scalars()
            .all()
        )
        earliest: dict[str, InstrumentCostProfile] = {}
        has_early: set[str] = set()
        for row in rows:
            earliest.setdefault(row.symbol, row)
            if row.effective_from <= BACKFILL_FROM:
                has_early.add(row.symbol)
        inserted = 0
        for symbol, source in earliest.items():
            if symbol in has_early:
                continue
            clone = InstrumentCostProfile(
                symbol=symbol,
                effective_from=BACKFILL_FROM,
                exchange=source.exchange,
                commission_mode=source.commission_mode,
                open_per_lot=source.open_per_lot,
                open_rate=source.open_rate,
                close_per_lot=source.close_per_lot,
                close_rate=source.close_rate,
                close_today_per_lot=source.close_today_per_lot,
                close_today_rate=source.close_today_rate,
                close_yesterday_per_lot=source.close_yesterday_per_lot,
                close_yesterday_rate=source.close_yesterday_rate,
                broker_per_lot_fee=source.broker_per_lot_fee,
                broker_rate=source.broker_rate,
                min_commission_per_order=source.min_commission_per_order,
                margin_exchange_rate=source.margin_exchange_rate,
                margin_broker_rate=source.margin_broker_rate,
                margin_holiday_rate=source.margin_holiday_rate,
                margin_holiday_multiplier=source.margin_holiday_multiplier,
                slippage_mode=source.slippage_mode,
                slippage_value=source.slippage_value,
                source=source.source,
                version=source.version,
                note=f"E2E backfill from {source.effective_from.isoformat()}",
                created_by="e2e-seed",
            )
            session.add(clone)
            inserted += 1
        await session.commit()
    print(f"[e2e-cost-history] inserted={inserted}")


if __name__ == "__main__":
    asyncio.run(main())
