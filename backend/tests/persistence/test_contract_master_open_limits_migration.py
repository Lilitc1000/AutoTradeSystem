"""合约主数据 open_* 列迁移：TQ raw 回填与降级只删新列。"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import current_head
from tests.persistence.alembic_helpers import execute_sql as _execute
from tests.persistence.alembic_helpers import fetch_all as _fetch_all
from tests.persistence.alembic_helpers import run_alembic as _alembic_ok

pytestmark = pytest.mark.db

_TABLE = "contract_masters"
_OPEN_LIMITS_PREVIOUS_REVISION = "a4b5c6d7e8f9"
_OPEN_LIMIT_COLUMNS = {
    "open_limit",
    "open_max_limit_order_volume",
    "open_min_limit_order_volume",
    "open_max_market_order_volume",
    "open_min_market_order_volume",
}


async def _table_exists(url: str, table: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
    return rows[0][0] is not None


async def _current_revision(url: str) -> str | None:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def test_open_limit_columns_backfill_from_tq_raw_and_downgrade() -> None:
    """a4b5→b5c6：新增 open_* 列并仅从 raw['TQ'] 安全回填；降级只删新列。"""
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    _alembic_ok("downgrade", _OPEN_LIMITS_PREVIOUS_REVISION, url=url)
    assert await _current_revision(url) == _OPEN_LIMITS_PREVIOUS_REVISION
    assert await _table_exists(url, _TABLE) is True

    async def _columns() -> set[str]:
        rows = await _fetch_all(
            url,
            "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=:table",
            {"table": _TABLE},
        )
        return {str(row[0]) for row in rows}

    columns_before = await _columns()
    assert _OPEN_LIMIT_COLUMNS.isdisjoint(columns_before)
    assert {"max_limit_order_volume", "min_limit_order_volume", "raw"} <= columns_before

    # 模拟历史 TQ raw：数字、字符串、空串、NaN、非正数；另有一行仅 CTP raw。
    rows = {
        "CF701": {
            "TQ": {
                "instrument_id": "CZCE.CF701",
                "open_limit": 10000.0,
                "open_max_limit_order_volume": 1000.0,
                "open_min_limit_order_volume": 1.0,
                "open_max_market_order_volume": 200.0,
                "open_min_market_order_volume": 1.0,
                "max_limit_order_volume": 999.0,
                "min_limit_order_volume": 9.0,
            }
        },
        "AP701": {
            "TQ": {
                "instrument_id": "CZCE.AP701",
                "open_limit": "",
                "open_max_limit_order_volume": "NaN",
                "open_min_limit_order_volume": 0.0,
                "open_max_market_order_volume": -1.0,
                "open_min_market_order_volume": "2.5",
            }
        },
        "CJ701": {"CTP": {"InstrumentID": "CJ701"}},
    }
    for contract, raw in rows.items():
        await _execute(
            url,
            "INSERT INTO contract_masters (exchange, contract, symbol, name, source, raw) "
            "VALUES ('CZCE', :contract, :symbol, :name, 'TQ', CAST(:raw AS jsonb))",
            {
                "contract": contract,
                "symbol": contract[:2],
                "name": contract,
                "raw": json.dumps(raw),
            },
        )

    _alembic_ok("upgrade", "head", url=url)
    assert await _current_revision(url) == current_head()
    assert await _columns() >= _OPEN_LIMIT_COLUMNS
    backfilled = await _fetch_all(
        url,
        "SELECT contract, open_limit, open_max_limit_order_volume, open_min_limit_order_volume, "
        "open_max_market_order_volume, open_min_market_order_volume, "
        "max_limit_order_volume, min_limit_order_volume, "
        "COALESCE(jsonb_exists(raw->'TQ', 'open_limit'), false) AS raw_has_open_limit "
        "FROM contract_masters WHERE contract IN (:a, :b, :c)",
        {"a": "CF701", "b": "AP701", "c": "CJ701"},
    )
    by_contract = {str(row[0]): row[1:] for row in backfilled}
    assert len(by_contract) == 3

    cf = by_contract["CF701"]
    assert cf[0] == Decimal("10000") and cf[1] == Decimal("1000") and cf[2] == Decimal("1")
    assert cf[3] == Decimal("200") and cf[4] == Decimal("1")
    # 迁移只写 open_*，不改变既有 max/min_limit_order_volume 语义（仍为 NULL）。
    assert cf[5] is None and cf[6] is None
    assert cf[7] is True  # raw TQ 保留

    ap = by_contract["AP701"]
    assert ap[0] is None and ap[1] is None and ap[2] is None
    assert ap[3] is None and ap[4] == Decimal("2.5")
    assert ap[5] is None and ap[6] is None

    cj = by_contract["CJ701"]
    assert all(value is None for value in cj[:7])
    assert cj[7] is False  # 仅 CTP raw，不回填

    # 降级只删 open_* 列；raw 与既有 max/min_limit_order_volume 保留。
    _alembic_ok("downgrade", _OPEN_LIMITS_PREVIOUS_REVISION, url=url)
    assert await _current_revision(url) == _OPEN_LIMITS_PREVIOUS_REVISION
    assert await _table_exists(url, _TABLE) is True
    columns_after = await _columns()
    assert _OPEN_LIMIT_COLUMNS.isdisjoint(columns_after)
    assert {"max_limit_order_volume", "min_limit_order_volume", "raw"} <= columns_after
    preserved = await _fetch_all(
        url,
        "SELECT contract, raw->'TQ'->>'open_limit' FROM contract_masters WHERE contract = 'CF701'",
    )
    assert preserved == [("CF701", "10000.0")]

    _alembic_ok("upgrade", "head", url=url)
    assert await _current_revision(url) == current_head()
