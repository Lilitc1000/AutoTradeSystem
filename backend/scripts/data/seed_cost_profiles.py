#!/usr/bin/env python3
"""幂等补种品种成本配置 seed（Wave RC-B2，设计 §8）。

迁移 ``a9b8c7d6e5f4`` 只在 ``upgrade`` 时写 seed；**已应用/已 stamp 的库不会
自动补行**。本脚本按路径加载同一迁移模块，复用其 ``SEED_PROFILES``/``_seed_rows``
（单一真相源，避免 seed 数据漂移），对缺失的 ``(symbol, effective_from)`` 执行
``INSERT ... ON CONFLICT DO NOTHING``：

- 空表：补齐全部 seed；
- 缺行：只补缺行；已有行（含管理员/BROKER_SETTLEMENT 版本）原样保留；
- 表不存在：fail-closed，提示先执行 ``alembic upgrade head``。

全品种口径（2026-11-21）：已确认的 21 个品种保持 ``source=EXCHANGE_DEFAULT``；
registry ``known_symbols()`` 中其余品种补 ``source=MANUAL`` 近似行（note 明示
“近似，不是逐合约官方标准”），保证金取 registry/catalog、手续费按“交易所标准 +
0.01 元/手”方向近似。缺交易所/乘数/有效保证金而无法形成 profile 的品种跳过并
在输出中回报，不编造数字。

可重复执行，不会重复插同 ``(symbol, effective_from)``。

用法（从 ``backend/`` 执行）：
    PYTHONPATH=src python3 scripts/data/seed_cost_profiles.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.common.settings import settings

_MIGRATION_FILE = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "a9b8c7d6e5f4_instrument_cost_profiles.py"
)
_TABLE = "instrument_cost_profiles"


@dataclass(frozen=True)
class SeedPlan:
    """待补种计划：总行数、近似行数、无法形成 profile 的品种说明。"""

    rows: list[dict[str, object]]
    approximate: int
    unavailable: tuple[str, ...]


@dataclass(frozen=True)
class SeedResult:
    """补种结果：inserted + skipped = seed 总行数。"""

    inserted: int
    skipped: int
    approximate: int = 0
    unavailable: tuple[str, ...] = ()


def _load_seed_module() -> ModuleType:
    """按路径加载迁移模块，复用其 seed 常量与展开逻辑。"""
    spec = importlib.util.spec_from_file_location("ats_cost_profile_seed", _MIGRATION_FILE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载迁移 seed 模块：{_MIGRATION_FILE}")
    module = importlib.util.module_from_spec(spec)
    # dataclass/typing 解析字符串注解时需要模块已注册在 sys.modules。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def seed_plan() -> SeedPlan:
    """展开迁移 seed + registry 全品种近似行（列/顺序由迁移模块统一决定）。"""
    module: Any = _load_seed_module()
    rows = list(module._seed_rows())  # noqa: SLF001 - 迁移模块 seed 行入口
    approximate, unavailable = module.approximate_profiles()
    return SeedPlan(
        rows=rows,
        approximate=len(approximate),
        unavailable=tuple(unavailable),
    )


def seed_rows() -> list[dict[str, object]]:
    """展开迁移 seed 为完整行（含全品种近似行）。"""
    return seed_plan().rows


async def seed_missing_profiles(dsn: str | None = None) -> SeedResult:
    """把缺失的 seed 行补进表；返回插入/跳过数量（幂等）。"""
    plan = seed_plan()
    rows = plan.rows
    if not rows:
        return SeedResult(
            inserted=0,
            skipped=0,
            approximate=plan.approximate,
            unavailable=plan.unavailable,
        )

    inserted = 0
    engine = create_async_engine(dsn or settings.database_url)
    try:
        async with engine.begin() as conn:
            exists = (
                await conn.execute(sa.text("SELECT to_regclass(:name)"), {"name": _TABLE})
            ).scalar_one()
            if exists is None:
                raise RuntimeError(
                    f"{_TABLE} 不存在；请先执行 alembic upgrade head，再运行本脚本"
                )
            table = sa.table(_TABLE, *[sa.column(column) for column in rows[0]])
            stmt = (
                pg_insert(table)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["symbol", "effective_from"])
                .returning(table.c.symbol, table.c.effective_from)
            )
            inserted = len((await conn.execute(stmt)).all())
    finally:
        await engine.dispose()
    return SeedResult(
        inserted=inserted,
        skipped=len(rows) - inserted,
        approximate=plan.approximate,
        unavailable=plan.unavailable,
    )


def main() -> int:
    try:
        result = asyncio.run(seed_missing_profiles())
    except Exception as exc:  # noqa: BLE001 - 命令行入口给可读错误，不抛裸 traceback
        print(f"[seed] 失败：{exc}", file=sys.stderr)
        return 1
    print(
        f"[seed] inserted={result.inserted} skipped={result.skipped} "
        f"total={result.inserted + result.skipped} "
        f"approximate={result.approximate} unavailable={len(result.unavailable)}"
    )
    if result.unavailable:
        print(f"[seed] 无法形成 profile 的品种：{', '.join(result.unavailable)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
