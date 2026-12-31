"""合约主数据可见性字段迁移：旧数据回填、列约束与降级除列。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import current_head
from tests.persistence.alembic_helpers import execute_sql as _execute
from tests.persistence.alembic_helpers import fetch_all as _fetch_all
from tests.persistence.alembic_helpers import run_alembic as _alembic_ok

pytestmark = pytest.mark.db

_TABLE = "contract_masters"
_PREVIOUS_REVISION = "b5c6d7e8f9a0"
_VISIBILITY_COLUMNS = {"last_seen_ctp_at", "last_seen_tq_at", "tq_absent_count"}


async def _current_revision(url: str) -> str | None:
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def _columns(url: str) -> set[str]:
    rows = await _fetch_all(
        url,
        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=:table",
        {"table": _TABLE},
    )
    return {str(row[0]) for row in rows}


async def test_visibility_columns_backfill_from_source_and_downgrade() -> None:
    """b5c6→c6d7：新增可见性列；按 source/source_ts 回填旧行；downgrade 只删新列。"""
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    assert await _current_revision(url) == current_head()
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert await _current_revision(url) == _PREVIOUS_REVISION
    assert _VISIBILITY_COLUMNS.isdisjoint(await _columns(url))

    ctp_tq_ts = datetime(2026, 12, 28, 1, 0, tzinfo=UTC)
    ctp_ts = datetime(2026, 12, 27, 1, 0, tzinfo=UTC)
    tq_ts = datetime(2026, 12, 26, 1, 0, tzinfo=UTC)
    test_ts = datetime(2026, 12, 25, 1, 0, tzinfo=UTC)
    seed_rows = (
        ("CF701", "CTP+TQ", ctp_tq_ts),
        ("AP701", "CTP", ctp_ts),
        ("CJ701", "TQ", tq_ts),
        ("RM701", "TEST", test_ts),
    )
    for contract, source, source_ts in seed_rows:
        await _execute(
            url,
            "INSERT INTO contract_masters (exchange, contract, symbol, name, source, source_ts, updated_at) "
            "VALUES ('CZCE', :contract, :symbol, :name, :source, :source_ts, :updated_at)",
            {
                "contract": contract,
                "symbol": contract[:2],
                "name": contract,
                "source": source,
                "source_ts": source_ts,
                "updated_at": source_ts,
            },
        )

    _alembic_ok("upgrade", "head", url=url)
    assert await _current_revision(url) == current_head()
    assert await _columns(url) >= _VISIBILITY_COLUMNS
    rows = await _fetch_all(
        url,
        "SELECT contract, last_seen_ctp_at, last_seen_tq_at, tq_absent_count FROM contract_masters ORDER BY contract",
    )
    by_contract = {str(row[0]): row[1:] for row in rows}
    assert by_contract["CF701"] == (ctp_tq_ts, ctp_tq_ts, 0)
    assert by_contract["AP701"] == (ctp_ts, None, 0)
    assert by_contract["CJ701"] == (None, tq_ts, 0)
    assert by_contract["RM701"] == (None, None, 0)

    # 降级只删三列，旧行数据保留；再升级可重建。
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert await _current_revision(url) == _PREVIOUS_REVISION
    assert _VISIBILITY_COLUMNS.isdisjoint(await _columns(url))
    assert await _fetch_all(url, "SELECT contract FROM contract_masters ORDER BY contract") == [
        ("AP701",),
        ("CF701",),
        ("CJ701",),
        ("RM701",),
    ]
    _alembic_ok("upgrade", "head", url=url)
    assert await _current_revision(url) == current_head()
    rehydrated = await _fetch_all(
        url,
        "SELECT last_seen_ctp_at, last_seen_tq_at, tq_absent_count FROM contract_masters WHERE contract='CF701'",
    )
    assert rehydrated == [(ctp_tq_ts, ctp_tq_ts, 0)]


async def test_visibility_columns_default_zero_and_not_null() -> None:
    """新列定义：last_seen_* 可空、tq_absent_count NOT NULL DEFAULT 0。"""
    url = resolve_test_db_url()
    _alembic_ok("upgrade", "head", url=url)
    rows = await _fetch_all(
        url,
        "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name=:table "
        "AND column_name IN ('last_seen_ctp_at','last_seen_tq_at','tq_absent_count')",
        {"table": _TABLE},
    )
    info = {str(row[0]): (str(row[1]), str(row[2])) for row in rows}
    assert info["last_seen_ctp_at"][0] == "YES"
    assert info["last_seen_tq_at"][0] == "YES"
    assert info["tq_absent_count"] == ("NO", "0")
