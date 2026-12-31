"""合约主数据迁移：建表/唯一键/索引/可重入回滚。"""

from __future__ import annotations

import pytest

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import current_head
from tests.persistence.alembic_helpers import fetch_all as _fetch_all
from tests.persistence.alembic_helpers import run_alembic as _alembic_ok

pytestmark = pytest.mark.db

_TABLE = "contract_masters"
_PREVIOUS_REVISION = "f2b3c4d5e6f7"
_ACK_TABLE = "trade_guard_event_acks"


async def _table_exists(url: str, table: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
    return rows[0][0] is not None


async def _current_revision(url: str) -> str | None:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def test_upgrade_creates_contract_masters_table_and_indexes() -> None:
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    assert await _current_revision(url) == current_head()
    assert await _table_exists(url, _TABLE) is True

    columns = await _fetch_all(
        url,
        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=:table",
        {"table": _TABLE},
    )
    names = {str(row[0]) for row in columns}
    assert names == {
        "id",
        "exchange",
        "contract",
        "symbol",
        "name",
        "tick_size",
        "multiplier",
        "open_date",
        "expire_date",
        "life_phase",
        "is_trading",
        "upper_limit",
        "lower_limit",
        "max_limit_order_volume",
        "min_limit_order_volume",
        "open_limit",
        "open_max_limit_order_volume",
        "open_min_limit_order_volume",
        "open_max_market_order_volume",
        "open_min_market_order_volume",
        "last_seen_ctp_at",
        "last_seen_tq_at",
        "tq_absent_count",
        "margin_rate",
        "source",
        "source_ts",
        "updated_at",
        "raw",
    }
    indexes = await _fetch_all(
        url,
        "SELECT indexname FROM pg_indexes WHERE tablename = :table",
        {"table": _TABLE},
    )
    assert {str(row[0]) for row in indexes} == {
        "pk_contract_masters",
        "uq_contract_masters_symbol_contract",
        "ix_contract_masters_contract",
        "ix_contract_masters_symbol_trading",
    }


async def test_roundtrip_downgrade_to_previous_head_then_upgrade() -> None:
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert await _current_revision(url) == _PREVIOUS_REVISION
    assert await _table_exists(url, _TABLE) is False
    # 下探只删除合约主数据表，不影响上一迁移的已读状态表。
    assert await _table_exists(url, _ACK_TABLE) is True
    _alembic_ok("upgrade", "head", url=url)
    assert await _current_revision(url) == current_head()
    assert await _table_exists(url, _TABLE) is True
