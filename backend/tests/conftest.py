"""测试公共 fixtures。"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from decimal import Decimal

import pytest
import pytest_asyncio

from futures_trading.trading.domain.model.instrument import Exchange, Instrument
from futures_trading.trading.infrastructure.persistence.database import Database

START = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


@pytest.fixture
def rb_instrument() -> Instrument:
    """螺纹钢主力合约（乘数 10，最小变动 1 元，保证金 12%）。"""
    return Instrument(
        symbol="rb",
        contract="rb2510",
        name="螺纹钢",
        exchange=Exchange.SHFE,
        multiplier=Decimal("10"),
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.12"),
    )


@pytest.fixture
def start_ts() -> datetime:
    return START


def resolve_test_db_url() -> str:
    """测试库 URL 解析（所有真实 PG fixture 统一入口）。

    安全防线：本套件的真实 PG fixture 测试后 DELETE 全表——URL 库名
    必须含 "_test" 后缀，否则拒绝（曾连生产库 autotrade 清空全部数据的事故，
    2026-10-21）。测试库由 compose 注入 ATS_TEST_DATABASE_URL（autotrade_test）。
    """
    url = os.getenv("ATS_TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("未设置 ATS_TEST_DATABASE_URL / DATABASE_URL，跳过真实 PG 测试")
    if "_test" not in url.rsplit("/", 1)[-1]:
        pytest.skip(f"拒绝在非测试库上运行删除性测试（{url.rsplit('@', 1)[-1]}）；请设置 ATS_TEST_DATABASE_URL")
    return url


@pytest_asyncio.fixture
async def db() -> Database:
    """真实 PostgreSQL（ATS_TEST_DATABASE_URL 或 DATABASE_URL 设置时可用）。

    未设置时自动跳过（对齐 doc_process_studio 的 db marker 模式）。
    表结构由 alembic 管理（真相源）；本 fixture 只负责幂等建表与测试后清数据——
    绝不 drop_all（那会删掉 alembic 的成果，曾导致 API 冒烟时 relation 不存在）。
    """
    url = resolve_test_db_url()
    from sqlalchemy import text

    from futures_trading.trading.infrastructure.persistence.base import Base

    database = Database(url)
    async with database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)  # 幂等：已存在则跳过
    yield database
    async with database.engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(text(f'DELETE FROM "{table.name}"'))
    await database.dispose()
