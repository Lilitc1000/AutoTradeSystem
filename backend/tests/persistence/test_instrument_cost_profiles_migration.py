"""Wave RC-B1/B2 迁移验证：instrument_cost_profiles 表/约束/索引/seed/升降级。

覆盖：

1. ``upgrade head`` 后建表、唯一键、CHECK（margin/source/slippage/费率）与
   ``(symbol, effective_from DESC)`` 索引；
2. **B2 seed**：常用品种的 ``EXCHANGE_DEFAULT`` 品种级基准（数量、关键费率、
   margin、``effective_from=2020-01-01`` 回溯口径、note 官方 URL 与合约例外说明）；
   其余 registry 品种补 ``source=MANUAL`` 近似行（note 明示非逐合约官方标准）；
3. 只有无法形成 profile 的品种不在表内（运行时 fail-closed 由 service 测试覆盖）；
4. 非法行被 DB 约束拒绝（LEGACY 来源、越界保证金、滑点 NONE 非 0、券商低于交易所）；
5. ``downgrade -1`` 删表，再 ``upgrade head`` 可重建并恢复 seed。

只在 ``_test`` 库执行（``resolve_test_db_url`` 拒绝非测试库）。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from futures_trading.common.instrument_registry import known_symbols
from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
_REVISION = "a9b8c7d6e5f4"
_PREVIOUS_REVISION = "c7d8e9f0a1b2"
# 当前 alembic head（新增迁移后同步）；本文件只验证 a9b8 迁移本身。
_HEAD_REVISION = "c2d3e4f5a6b7"
_TABLE = "instrument_cost_profiles"
_MIGRATION_FILE = BACKEND_DIR / "migrations" / "versions" / f"{_REVISION}_instrument_cost_profiles.py"
_SEED_COUNT = 21  # 已确认 EXCHANGE_DEFAULT 品种数
_CONFIRMED_SYMBOLS = {
    "rb",
    "hc",
    "cu",
    "ag",
    "au",
    "i",
    "j",
    "jm",
    "m",
    "y",
    "TA",
    "MA",
    "CF",
    "IF",
    "IC",
    "IH",
    "IM",
    "T",
    "TF",
    "TS",
    "TL",
}
# registry 全品种（含 catalog 小写品种）；无法形成 profile 的品种本次为 0。
_TOTAL_COUNT = len(known_symbols())

_INSERT = """
INSERT INTO instrument_cost_profiles (
    symbol, effective_from, exchange, commission_mode, margin_exchange_rate
) VALUES ('rb', '2026-01-01', 'SHFE', 'PER_LOT', 0.12)
"""


def _load_migration_module() -> Any:
    """按路径加载迁移模块，读取 SEED_PROFILES/URL 常量（避免测试硬编码漂移）。"""
    spec = importlib.util.spec_from_file_location("cost_profiles_migration", _MIGRATION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _alembic(*args: str, url: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        check=False,
    )


def _alembic_ok(*args: str, url: str) -> None:
    proc = _alembic(*args, url=url)
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n{proc.stderr}\n{proc.stdout}"
    )


async def _execute(url: str, sql: str, params: dict[str, Any] | None = None) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params or {})
    finally:
        await engine.dispose()


async def _fetch_all(url: str, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def _table_exists(url: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{_TABLE}"})
    return rows[0][0] is not None


async def _current_revision(url: str) -> str | None:
    if not await _table_exists_rev(url):
        return None
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def _table_exists_rev(url: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass('public.alembic_version')")
    return rows[0][0] is not None


async def _ensure_head(url: str) -> None:
    """把测试库对齐到 head（create_all 与 alembic 混用时的幂等处理）。"""
    current = await _current_revision(url)
    if current == _HEAD_REVISION and await _table_exists(url):
        return

    await _execute(url, f"DROP TABLE IF EXISTS {_TABLE} CASCADE")
    if await _table_exists_rev(url):
        # 测试库 schema 可能由 Base.metadata.create_all 建出：先对齐上一 revision，
        # 再只应用本迁移，避免 DuplicateTable。
        _alembic_ok("stamp", _PREVIOUS_REVISION, url=url)
        _alembic_ok("upgrade", "head", url=url)
    else:
        _alembic_ok("upgrade", "head", url=url)


async def _rebuild_with_seed(url: str) -> None:
    """强制重跑本迁移的 upgrade，保证每个用例看到迁移 seed（不依赖历史库状态）。"""
    await _ensure_head(url)
    await _execute(url, f"DROP TABLE IF EXISTS {_TABLE} CASCADE")
    _alembic_ok("stamp", _PREVIOUS_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)


async def _cleanup(url: str) -> None:
    if await _table_exists(url):
        await _execute(url, f'DELETE FROM "{_TABLE}"')


@pytest_asyncio.fixture
async def migration_url() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    await _rebuild_with_seed(url)
    try:
        yield url
    finally:
        await _cleanup(url)
        await _ensure_head(url)


async def test_upgrade_creates_table_constraints_and_seed(migration_url: str) -> None:
    url = migration_url
    assert await _table_exists(url) is True
    module = _load_migration_module()
    assert len(module.SEED_PROFILES) == _SEED_COUNT
    # upgrade 写入已确认 seed + registry 全品种近似行。
    assert (await _fetch_all(url, f"SELECT count(*) FROM {_TABLE}"))[0][0] == _TOTAL_COUNT

    constraints = {
        row[0]
        for row in await _fetch_all(
            url,
            "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(:table)",
            {"table": f"public.{_TABLE}"},
        )
    }
    for name in (
        "uq_instrument_cost_profiles_symbol_effective_from",
        "ck_instrument_cost_profiles_commission_mode",
        "ck_instrument_cost_profiles_slippage_mode",
        "ck_instrument_cost_profiles_source",
        "ck_instrument_cost_profiles_margin_exchange_rate",
        "ck_instrument_cost_profiles_margin_broker_rate",
        "ck_instrument_cost_profiles_margin_holiday_rate",
        "ck_instrument_cost_profiles_margin_holiday_multiplier",
        "ck_instrument_cost_profiles_slippage_value",
        "ck_instrument_cost_profiles_broker_per_lot_fee",
        "ck_instrument_cost_profiles_rates_non_negative",
    ):
        assert name in constraints, name

    index = (
        await _fetch_all(
            url,
            "SELECT indexdef FROM pg_indexes WHERE tablename = :table AND indexname = :index",
            {"table": _TABLE, "index": "ix_instrument_cost_profiles_symbol_effective_from"},
        )
    )[0][0]
    assert "symbol" in index
    assert "DESC" in index


async def test_seed_rows_are_baselines_or_marked_approximate(migration_url: str) -> None:
    """公共口径一致；EXCHANGE_DEFAULT 可追溯官方，MANUAL 必须明示近似。"""
    url = migration_url
    rows = await _fetch_all(
        url,
        "SELECT symbol, effective_from, exchange, commission_mode, source, version, "
        "slippage_mode, slippage_value, broker_per_lot_fee, note "
        f"FROM {_TABLE} ORDER BY symbol",
    )
    assert len(rows) == _TOTAL_COUNT
    confirmed = {row.symbol for row in rows if row.source == "EXCHANGE_DEFAULT"}
    assert confirmed == _CONFIRMED_SYMBOLS
    assert {row.symbol for row in rows if row.source == "MANUAL"} == (
        set(known_symbols()) - _CONFIRMED_SYMBOLS
    )
    for row in rows:
        assert row.effective_from == date(2020, 1, 1), row.symbol
        assert row.version == 1, row.symbol
        assert row.slippage_mode == "NONE", row.symbol
        assert Decimal(row.slippage_value) == Decimal("0"), row.symbol
        assert Decimal(row.broker_per_lot_fee) == Decimal("0.01"), row.symbol
        # 生效日回溯必须显式披露口径，不能被当作历史逐日精确费率。
        assert "回溯基准" in row.note and "相对比较" in row.note, row.symbol
        if row.source == "EXCHANGE_DEFAULT":
            assert "http" in row.note, row.symbol
            assert "保证金沿用当前 registry 近似值" in row.note, row.symbol
            assert "待交易所/结算单校准" in row.note, row.symbol
        else:
            assert row.source == "MANUAL", row.symbol
            assert "全品种近似 seed" in row.note, row.symbol
            assert "不是逐合约官方标准" in row.note, row.symbol
            assert "registry/catalog" in row.note, row.symbol

    # 未 seed 品种：表内无行（首次使用由 service 返回 COST_PROFILE_NOT_FOUND）。
    missing = await _fetch_all(
        url, f"SELECT count(*) FROM {_TABLE} WHERE symbol = :symbol", {"symbol": "zz"}
    )
    assert missing[0][0] == 0


async def test_seed_key_symbols_rates_margin_and_contract_exceptions(
    migration_url: str,
) -> None:
    """关键品种费率/保证金/合约例外 note（品种级，不拆 contract_pattern）。"""
    url = migration_url
    rows = await _fetch_all(
        url,
        "SELECT symbol, exchange, commission_mode, source, open_per_lot, open_rate, close_rate, "
        "close_today_per_lot, close_today_rate, close_yesterday_rate, margin_exchange_rate, note "
        f"FROM {_TABLE}",
    )
    by_symbol = {row.symbol: row for row in rows}
    assert set(by_symbol) == set(known_symbols())
    assert {symbol for symbol in by_symbol if by_symbol[symbol].source == "EXCHANGE_DEFAULT"} == (
        _CONFIRMED_SYMBOLS
    )

    module = _load_migration_module()

    rb = by_symbol["rb"]
    assert (rb.exchange, rb.commission_mode) == ("SHFE", "BY_NOTIONAL")
    assert Decimal(rb.open_rate) == Decimal("0.0001")
    assert Decimal(rb.close_rate) == Decimal("0.0001")
    assert Decimal(rb.close_today_rate) == Decimal("0.0001")
    assert Decimal(rb.close_yesterday_rate) == Decimal("0.0001")
    assert Decimal(rb.margin_exchange_rate) == Decimal("0.12")
    assert module.SHFE_FEE_URL in rb.note
    assert "RB 1/5/10" in rb.note

    au = by_symbol["au"]
    assert au.commission_mode == "PER_LOT"
    assert Decimal(au.open_per_lot) == Decimal("10")
    assert Decimal(au.close_today_per_lot) == Decimal("0")
    assert Decimal(au.margin_exchange_rate) == Decimal("0.09")
    assert "AU 6/12" in au.note

    ag = by_symbol["ag"]
    assert Decimal(ag.open_rate) == Decimal("0.00001")
    assert "AG 6/12" in ag.note

    if_row = by_symbol["IF"]
    assert Decimal(if_row.open_rate) == Decimal("0.000023")
    assert Decimal(if_row.close_today_rate) == Decimal("0.00023")
    assert module.CFFEX_FEE_URL in if_row.note

    # IH/IM 在 _SPECS 之外，保证金必须取 instrument_catalog.json 的真实目录值，
    # 不能沿用 IF/IC 的 0.12（P0：伪造保证金）。
    for symbol, margin in {"IH": "0.15", "IM": "0.18"}.items():
        row = by_symbol[symbol]
        assert Decimal(row.margin_exchange_rate) == Decimal(margin), symbol
        assert "instrument_catalog.json" in row.note, symbol
        assert margin in row.note, symbol

    for symbol, margin in {"T": "0.03", "TF": "0.02", "TS": "0.01", "TL": "0.05"}.items():
        row = by_symbol[symbol]
        assert Decimal(row.open_per_lot) == Decimal("3")
        assert Decimal(row.close_today_per_lot) == Decimal("0")
        assert Decimal(row.margin_exchange_rate) == Decimal(margin)

    for symbol in ("TA", "MA", "CF"):
        assert module.CZCE_FEE_URL in by_symbol[symbol].note
    for symbol in ("i", "j", "jm", "m", "y"):
        assert module.DCE_FEE_URL in by_symbol[symbol].note
        # DCE 官网首页不能冒充具体公告；note 必须如实标注待补。
        assert "具体公告链接待补" in by_symbol[symbol].note


async def test_seed_margins_match_registry(migration_url: str) -> None:
    """所有 seed 保证金必须与 registry 有效值一致（_SPECS 优先，其次 catalog）。"""
    from futures_trading.common.instrument_registry import get_instrument

    url = migration_url
    rows = await _fetch_all(url, f"SELECT symbol, margin_exchange_rate FROM {_TABLE}")
    assert len(rows) == _TOTAL_COUNT
    for row in rows:
        assert Decimal(row.margin_exchange_rate) == get_instrument(row.symbol).margin_rate, row.symbol

    # 无 registry/catalog 依据的大写品种不得 seed（禁止编造保证金）；
    # catalog 的小写品种（lc/si/ps/sc）随 registry 补近似行。
    missing = await _fetch_all(
        url,
        f"SELECT symbol FROM {_TABLE} WHERE symbol IN ('LC', 'SI', 'PS', 'SC')",
    )
    assert missing == []
    catalog_lower = await _fetch_all(
        url,
        f"SELECT symbol, source FROM {_TABLE} WHERE symbol IN ('lc', 'si', 'ps', 'sc') "
        "ORDER BY symbol",
    )
    assert [(row.symbol, row.source) for row in catalog_lower] == [
        ("lc", "MANUAL"),
        ("ps", "MANUAL"),
        ("sc", "MANUAL"),
        ("si", "MANUAL"),
    ]


async def test_constraints_reject_invalid_rows(migration_url: str) -> None:
    url = migration_url
    # 清掉 seed 再插入，避免 rb@2026-01-01 唯一键冲突。
    await _execute(url, f"DELETE FROM {_TABLE}")
    await _execute(url, _INSERT)

    with pytest.raises(IntegrityError):
        await _execute(url, _INSERT)  # 同一 (symbol, effective_from)

    invalid = (
        # LEGACY 来源不允许
        "INSERT INTO instrument_cost_profiles "
        "(symbol, effective_from, exchange, commission_mode, margin_exchange_rate, source) "
        "VALUES ('rb', '2026-01-01', 'SHFE', 'PER_LOT', 0.12, 'LEGACY')",
        # 保证金率越界
        "INSERT INTO instrument_cost_profiles "
        "(symbol, effective_from, exchange, commission_mode, margin_exchange_rate) "
        "VALUES ('rb', '2026-01-01', 'SHFE', 'PER_LOT', 1.5)",
        "INSERT INTO instrument_cost_profiles "
        "(symbol, effective_from, exchange, commission_mode, margin_exchange_rate) "
        "VALUES ('rb', '2026-01-01', 'SHFE', 'PER_LOT', 0)",
        # 滑点 NONE 但 value 非 0
        "INSERT INTO instrument_cost_profiles "
        "(symbol, effective_from, exchange, commission_mode, margin_exchange_rate, "
        "slippage_mode, slippage_value) "
        "VALUES ('ag', '2026-01-01', 'SHFE', 'PER_LOT', 0.12, 'NONE', 1)",
        # 券商保证金低于交易所
        "INSERT INTO instrument_cost_profiles "
        "(symbol, effective_from, exchange, commission_mode, margin_exchange_rate, margin_broker_rate) "
        "VALUES ('cu', '2026-01-01', 'SHFE', 'PER_LOT', 0.12, 0.10)",
        # 负的券商每手加收
        "INSERT INTO instrument_cost_profiles "
        "(symbol, effective_from, exchange, commission_mode, margin_exchange_rate, broker_per_lot_fee) "
        "VALUES ('al', '2026-01-01', 'SHFE', 'PER_LOT', 0.12, -0.01)",
    )
    for sql in invalid:
        with pytest.raises(IntegrityError):
            await _execute(url, sql)

    assert (await _fetch_all(url, f"SELECT count(*) FROM {_TABLE}"))[0][0] == 1


async def test_downgrade_drops_table_and_reupgrade(migration_url: str) -> None:
    url = migration_url
    await _execute(url, f"DELETE FROM {_TABLE}")
    # 用明确 revision：不能用 -1，否则 head 新增迁移后降级的不是本迁移。
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert await _table_exists(url) is False
    assert await _current_revision(url) == _PREVIOUS_REVISION

    _alembic_ok("upgrade", "head", url=url)
    assert await _table_exists(url) is True
    assert await _current_revision(url) == _HEAD_REVISION
    # 重建 upgrade 同样执行 seed（测试库可重复重建）。
    assert (await _fetch_all(url, f"SELECT count(*) FROM {_TABLE}"))[0][0] == _TOTAL_COUNT
