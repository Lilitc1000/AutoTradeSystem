"""滚动名单 live 测试共享构造（非 test_ 文件，避免被 pytest 收集）。"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.security import hash_password
from futures_trading.common.trading_calendar import next_trading_day, previous_trading_day
from futures_trading.trading.application import strategy as strategy_service
from futures_trading.trading.domain.universe import (
    CatalogEntry,
    CatalogSnapshot,
    RawDayRow,
    SymbolBars,
    build_trading_day_window,
    evaluate_universe,
    normalize_auto_universe,
    universe_policy_hash,
)
from futures_trading.trading.infrastructure.persistence import models
from tests.application._strategy_live_runtime_support import _ir as _base_ir

AS_OF = date(2026, 1, 9)  # 周五
EFFECTIVE = date(2026, 1, 12)  # 下周一（周五 21:00 夜盘起）
PREVIOUS = date(2026, 1, 8)
RAW_POLICY: dict[str, Any] = {
    "mode": "auto_turnover",
    "eligibility_groups": ["RETAIL"],
    "window_trading_days": 3,
    "min_avg_turnover_yuan": 100,
}
NORMALIZED_POLICY = normalize_auto_universe(RAW_POLICY)
POLICY_HASH = universe_policy_hash(NORMALIZED_POLICY)
HIGH_THRESHOLD_RAW = {**RAW_POLICY, "min_avg_turnover_yuan": 10**9}
HIGH_THRESHOLD_POLICY = normalize_auto_universe(HIGH_THRESHOLD_RAW)
HIGH_THRESHOLD_HASH = universe_policy_hash(HIGH_THRESHOLD_POLICY)

AUTO_CODE = (
    "from futures_trading.strategy_sdk import Strategy, CodeContext, Bar\n"
    "\n"
    "class UniverseLiveDemo(Strategy):\n"
    "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:\n"
    "        ctx.open(bar.symbol, 'LONG', lots=1)\n"
    "\n"
    "class AlwaysOpen(Strategy):\n"
    "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:\n"
    "        if ctx.position(bar.symbol) is None:\n"
    "            ctx.open(bar.symbol, 'LONG', lots=1)\n"
)


def auto_code_plan(policy: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "custom_code",
        "universe": dict(policy or NORMALIZED_POLICY),
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "demo",
                "name": "示例",
                "summary": "示例规则",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def auto_ir_contract(policy: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """auto PLAN + IR：复用既有 IR 规则构造 helper，仅替换 universe 为 auto policy。"""
    normalized = dict(policy or NORMALIZED_POLICY)
    plan = auto_code_plan(normalized)
    plan["source"] = "form_generated"
    plan["rules"] = [{**plan["rules"][0], "id": "s1", "name": "s1", "summary": "规则 s1"}]
    ir = _base_ir()
    ir["universe"] = dict(normalized)
    return plan, ir


async def make_user(db: Any, username: str, *, role: str = "user") -> Any:
    async with db.session() as session:
        user = models.WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role=role,
            live_enabled=role == "admin",
        )
        session.add(user)
        await session.flush()
        await session.refresh(user)
        return user


async def make_account(db: Any, account_id: int, *, owner_id: int, environment: str = "SIM") -> None:
    async with db.session() as session:
        session.add(
            models.TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"uni-{account_id}",
                broker_id="9999",
                environment=environment,
                user_id=f"uni-u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=True,
            )
        )


async def create_auto_code_instance(
    _db: Any,
    user: Any,
    *,
    name: str = "auto-code",
    policy: dict[str, Any] | None = None,
    source_code: str | None = None,
) -> str:
    created = await strategy_service.create_strategy(
        name=name,
        mode="CODE",
        plan=auto_code_plan(policy),
        source_code=source_code or AUTO_CODE,
        code={"entrypoints": {"demo": "UniverseLiveDemo"}},
        owner_id=int(user.id),
        is_admin=False,
    )
    instance = await strategy_service.create_instance(
        str(created["strategy_id"]), version=1, owner_id=int(user.id), is_admin=False
    )
    return str(instance["instance_id"])


async def create_auto_ir_instance(
    _db: Any,
    user: Any,
    *,
    name: str = "auto-ir",
    policy: dict[str, Any] | None = None,
) -> str:
    plan, ir = auto_ir_contract(policy)
    created = await strategy_service.create_strategy(
        name=name,
        mode="IR",
        plan=plan,
        ir=ir,
        owner_id=int(user.id),
        is_admin=False,
    )
    instance = await strategy_service.create_instance(
        str(created["strategy_id"]), version=1, owner_id=int(user.id), is_admin=False
    )
    return str(instance["instance_id"])


async def activate_instance(
    db: Any,
    instance_id: str,
    *,
    account_id: int | None = None,
    status: str = "RUNNING",
    environment: str = "SIM",
) -> None:
    async with db.session() as session:
        instance = (
            await session.execute(
                select(models.StrategyInstance).where(models.StrategyInstance.instance_id == instance_id)
            )
        ).scalar_one_or_none()
        assert instance is not None
        instance.status = status
        instance.account_id = account_id
        instance.execution_environment = environment if account_id is not None else None
        instance.bound_at = datetime(2026, 1, 9, 16, 30) if account_id is not None else None
        instance.updated_at = datetime(2026, 1, 9, 16, 30)


def _catalog_entry(symbol: str) -> CatalogEntry:
    return CatalogEntry(
        symbol=symbol,
        name=f"{symbol}-name",
        exchange="SHFE",
        group="RETAIL",
        group_label="散户可做",
        multiplier=Decimal("10"),
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.12"),
    )


def make_resolution(
    policy: dict[str, Any],
    as_of: date,
    *,
    member_symbols: tuple[str, ...] = ("rb",),
    other_symbols: tuple[str, ...] = ("ap", "i"),
    volume: str = "10",
) -> Any:
    """合成可复现 UniverseResolution：member_symbols 达阈值；other 有完整窗口但低于阈值。"""
    window = build_trading_day_window(as_of, int(policy["window_trading_days"]), previous_trading_day)
    effective = next_trading_day(as_of)
    symbols = [*member_symbols, *[s for s in other_symbols if s not in member_symbols]]
    catalog = CatalogSnapshot(entries={symbol: _catalog_entry(symbol) for symbol in symbols}, digest="c" * 64)
    bars: dict[str, SymbolBars] = {}
    for symbol in symbols:
        rows = tuple(
            RawDayRow(
                trading_day=day,
                close=Decimal("10"),
                volume=Decimal(volume) if symbol in member_symbols else Decimal("0"),
            )
            for day in window
        )
        bars[symbol] = SymbolBars(symbol=symbol, rows=rows, has_file=True)
    return evaluate_universe(
        normalize_auto_universe(policy),
        as_of=as_of,
        effective_trading_day=effective,
        window_days=window,
        catalog=catalog,
        symbol_bars=bars,
        evaluated_at=datetime(as_of.year, as_of.month, as_of.day, 16, 35, tzinfo=UTC),
    )


def _member_payload(symbol: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "name": f"{symbol}-name",
        "group": "RETAIL",
        "group_label": "散户可做",
        "total_turnover_yuan": "300",
        "avg_turnover_yuan": "100",
        "observed_days": 3,
        "window_start_day": "2026-01-07",
        "window_end_day": "2026-01-09",
    }


async def seed_snapshot(
    db: Any,
    *,
    as_of: date = AS_OF,
    effective: date = EFFECTIVE,
    policy_hash: str = POLICY_HASH,
    policy: dict[str, Any] | None = None,
    members: tuple[str, ...] = ("rb", "i"),
    nonce: str = "",
) -> Any:
    """直接落一份快照（测试种子/初始种子场景）；hash 由 nonce 保证唯一。"""
    digest = hashlib.sha256(f"snap:{policy_hash}:{as_of}:{effective}:{members}:{nonce}".encode()).hexdigest()
    async with db.session() as session:
        row = models.UniverseSnapshot(
            policy_hash=policy_hash,
            as_of_trading_day=as_of,
            effective_trading_day=effective,
            policy=dict(policy or NORMALIZED_POLICY),
            members=[_member_payload(symbol) for symbol in members],
            member_count=len(members),
            candidate_count=2,
            catalog_digest="a" * 64,
            input_digest="b" * 64,
            snapshot_hash=digest,
            evaluated_at=datetime(2026, 1, 9, 16, 35, tzinfo=UTC),
            created_at=datetime(2026, 1, 9, 16, 35, tzinfo=UTC),
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)
        return row


def bar(symbol: str, minutes: int, ts: datetime, price: str, *, contract: str | None = None) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal("100"),
        contract=contract or f"{symbol}2605",
        final=True,
    )


__all__ = [
    "AS_OF",
    "AUTO_CODE",
    "EFFECTIVE",
    "HIGH_THRESHOLD_HASH",
    "HIGH_THRESHOLD_POLICY",
    "HIGH_THRESHOLD_RAW",
    "NORMALIZED_POLICY",
    "POLICY_HASH",
    "PREVIOUS",
    "RAW_POLICY",
    "activate_instance",
    "auto_code_plan",
    "auto_ir_contract",
    "bar",
    "create_auto_code_instance",
    "create_auto_ir_instance",
    "make_account",
    "make_resolution",
    "make_user",
    "seed_snapshot",
]
