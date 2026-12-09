"""R-10 配置解析与出口评估（W12-C2）。

覆盖 §8.2.2 校验/默认/关闭、§8.2.3 计算模型、§8.2.4 数据新鲜度与
R10-A1..A16 中可由纯后端 pytest 覆盖的矩阵项。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.risk_ports import PositionSnapshot
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.risk_protection import margin_risk as mr
from futures_trading.trading.application.risk_protection import ports as risk_ports
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

CODE = "class Demo: pass"
CAPITAL = Decimal("1000000")


# ---------------------------------------------------------------- 配置解析
def test_default_limits_are_30_and_90() -> None:
    """R10-A16 / INV-R10-14：键缺失 → 30%/90%。"""
    config = mr.parse_risk_config({})
    assert config.max_symbol_margin_pct == Decimal("0.30")
    assert config.max_total_margin_pct == Decimal("0.90")
    assert config.source == "default"
    assert config.defaults_applied is True


def test_version_overrides_and_null_closes() -> None:
    config = mr.parse_risk_config(
        {"risk": {"max_symbol_margin_pct": "0.25", "max_total_margin_pct": None}}
    )
    assert config.max_symbol_margin_pct == Decimal("0.25")
    assert config.max_total_margin_pct is None
    assert config.source == "version"
    assert config.defaults_applied is False


def test_partial_risk_uses_default_for_missing_key() -> None:
    config = mr.parse_risk_config({"risk": {"max_symbol_margin_pct": "0.2"}})
    assert config.max_symbol_margin_pct == Decimal("0.2")
    assert config.max_total_margin_pct == Decimal("0.90")
    assert config.defaults_applied is True


@pytest.mark.parametrize(
    "risk",
    [
        {"max_symbol_margin_pct": "0"},
        {"max_symbol_margin_pct": "-0.1"},
        {"max_symbol_margin_pct": "1.5"},
        {"max_symbol_margin_pct": "abc"},
        {"max_symbol_margin_pct": ""},
        {"max_symbol_margin_pct": "0.1234567"},
        {"unknown_key": "0.3"},
    ],
)
def test_invalid_risk_config_is_rejected(risk: dict[str, object]) -> None:
    """R10-A11 / INV-R10-13：非法配置 422 RISK_CONFIG_INVALID，版本不落库。"""
    with pytest.raises(mr.RiskConfigError) as exc_info:
        mr.parse_risk_config({"risk": risk})
    assert exc_info.value.code == "RISK_CONFIG_INVALID"


def test_risk_must_be_mapping() -> None:
    with pytest.raises(mr.RiskConfigError):
        mr.parse_risk_config({"risk": "0.3"})


def test_freeze_risk_limits_shape() -> None:
    config = mr.parse_risk_config({"risk": {"max_symbol_margin_pct": "0.30"}})
    frozen = mr.freeze_risk_limits(config, version=3)
    assert frozen["max_symbol_margin_pct"] == "0.3"
    assert frozen["max_total_margin_pct"] == "0.9"
    assert frozen["source_version"] == 3
    assert frozen["defaults_applied"] is True
    datetime.fromisoformat(frozen["frozen_at"])


def test_parse_frozen_limits_fail_closed() -> None:
    with pytest.raises(mr.RiskDataUnavailable):
        mr.parse_frozen_limits(None)
    with pytest.raises(mr.RiskDataUnavailable):
        mr.parse_frozen_limits({"max_symbol_margin_pct": "0.3"})
    with pytest.raises(mr.RiskDataUnavailable):
        mr.parse_frozen_limits(
            {"max_symbol_margin_pct": "0", "max_total_margin_pct": "0.9"}
        )


def test_describe_risk_falls_back_on_invalid_history() -> None:
    limits, source = mr.describe_risk({"risk": {"max_symbol_margin_pct": "0"}})
    assert limits == {
        "max_symbol_margin_pct": "0.3",
        "max_total_margin_pct": "0.9",
    }
    assert source == "default"


# ---------------------------------------------------------------- DB 夹具
# m 注册表近似值（multiplier 10 / margin_rate 0.10）；RC-D 后保证金只看 profile。
_PROFILE_MARGIN = {"m": Decimal("0.10"), "rb": Decimal("0.12")}


async def _seed_cost_profile(
    db: Database,
    symbol: str,
    *,
    margin_rate: Decimal | None = None,
    margin_holiday_rate: Decimal | None = None,
    broker_rate: Decimal | None = None,
) -> None:
    """seed 品种级成本配置（默认交易所标准、不加收）；同键幂等。"""
    async with db.session() as session:
        existing = (
            await session.execute(
                select(models.InstrumentCostProfile.id).where(
                    models.InstrumentCostProfile.symbol == symbol,
                    models.InstrumentCostProfile.effective_from == date(2020, 1, 1),
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return
        session.add(
            models.InstrumentCostProfile(
                symbol=symbol,
                effective_from=date(2020, 1, 1),
                exchange="DCE" if symbol == "m" else "SHFE",
                commission_mode="PER_LOT",
                open_per_lot=Decimal("1"),
                close_today_per_lot=Decimal("1"),
                close_yesterday_per_lot=Decimal("1"),
                margin_exchange_rate=margin_rate or _PROFILE_MARGIN[symbol],
                margin_broker_rate=broker_rate,
                margin_holiday_rate=margin_holiday_rate,
                source="EXCHANGE_DEFAULT",
                version=1,
            )
        )


async def _seed_instance(
    db: Database,
    *,
    risk_limits: dict[str, object] | None = None,
    capital_slice: Decimal = CAPITAL,
    cost_profiles: tuple[str, ...] = ("m", "rb"),
) -> str:
    for symbol in cost_profiles:
        await _seed_cost_profile(db, symbol)
    suffix = uuid.uuid4().hex[:8]
    async with db.session() as session:
        user = models.WebUser(
            username=f"r10-{suffix}",
            password_hash="x",
            role="user",
        )
        session.add(user)
        await session.flush()
        strategy = models.Strategy(
            strategy_id=f"stg-{suffix}",
            name="r10",
            owner_id=int(user.id),
            type="USER",
            universe=[],
            code=CODE,
            params_schema={},
            current_version=1,
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        version = models.StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params={},
            code=CODE,
            code_hash="hash",
            params_schema={},
        )
        session.add(version)
        await session.flush()
        instance = models.StrategyInstance(
            instance_id=f"si-{suffix}",
            owner_id=int(user.id),
            strategy_pk=strategy.id,
            strategy_version_pk=version.id,
            param_version=1,
            mode="SIM",
            status="RUNNING",
            subscriptions=[],
            state={},
            risk_limits=risk_limits
            if risk_limits is not None
            else mr.freeze_risk_limits(mr.parse_risk_config({}), version=1),
            capital_slice=capital_slice,
            slice_peak=capital_slice,
            daily_pnl=Decimal("0"),
        )
        session.add(instance)
        await session.flush()
        return instance.instance_id


async def _ensure_account(db: Database, account_id: int) -> None:
    """测试用交易账号（orders.account_id 外键）。"""
    async with db.session() as session:
        if await session.get(models.TradeAccount, account_id) is not None:
            return
        session.add(
            models.TradeAccount(
                id=account_id,
                name=f"acct-{account_id}",
                user_id=f"u{account_id}",
                encrypted_password="x",
                md_front="tcp://127.0.0.1:1",
                trade_front="tcp://127.0.0.1:1",
            )
        )


async def _seed_position(
    db: Database,
    instance_id: str,
    *,
    contract: str,
    symbol: str,
    price: str,
    quantity: str,
    direction: str = "LONG",
    order_id: str | None = None,
    account_id: int | None = None,
) -> None:
    if account_id is not None:
        await _ensure_account(db, account_id)
    async with db.session() as session:
        oid = order_id or f"o-{contract}-{direction}"
        order = models.Order(
            order_id=oid,
            idempotency_key=f"k-{oid}",
            instance_id=instance_id,
            account_id=account_id,
            contract=contract,
            symbol=symbol,
            direction=direction,
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal(price),
            status="FILLED",
            filled_quantity=Decimal(quantity),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=Decimal(quantity),
                price=Decimal(price),
                commission=Decimal("0"),
                ts=datetime.now(),
            )
        )
        await session.flush()


async def _seed_open_order(
    db: Database,
    instance_id: str,
    *,
    contract: str,
    symbol: str,
    price: str,
    quantity: str,
    filled: str = "0",
    order_id: str = "o-open",
) -> None:
    async with db.session() as session:
        session.add(
            models.Order(
                order_id=order_id,
                idempotency_key=f"k-{order_id}",
                instance_id=instance_id,
                contract=contract,
                symbol=symbol,
                direction="LONG",
                offset="OPEN",
                quantity=Decimal(quantity),
                price_type="LIMIT",
                limit_price=Decimal(price),
                status="PENDING",
                filled_quantity=Decimal(filled),
            )
        )


def _cmd(
    instance_id: str,
    *,
    symbol: str = "m",
    contract: str = "m2701",
    price: str = "300000",
    quantity: str = "1",
    offset: Offset = Offset.OPEN,
    price_type: PriceType = PriceType.LIMIT,
    account_id: int | None = None,
) -> OrderCommand:
    return OrderCommand(
        instance_id=instance_id,
        contract=contract,
        symbol=symbol,
        direction=Direction.LONG,
        offset=offset,
        quantity=Quantity(Decimal(quantity)),
        price_type=price_type,
        limit_price=Price(Decimal(price)) if price_type is PriceType.LIMIT else None,
        signal_id="sig-1",
        account_id=account_id,
    )


def _no_quote(_symbol: str, _contract: str | None = None) -> dict[str, object] | None:
    return None


def _no_main(_symbol: str) -> str:
    return ""


async def _evaluate(
    db: Database,
    command: OrderCommand,
    *,
    quote=_no_quote,
    now: datetime | None = None,
) -> mr.MarginDenial | None:
    async with db.session() as session:
        return await mr.evaluate_open_margin(
            command,
            session,
            quote_payload=quote,
            main_contract=_no_main,
            now=now,
        )


# ---------------------------------------------------------------- 评估矩阵
async def test_exact_symbol_limit_passes(db: Database) -> None:
    """R10-A1：单品种占用恰好 30% 通过（严格大于才拒绝）。"""
    instance_id = await _seed_instance(db)
    # m：multiplier 10 × margin_rate 0.10 = 1.0/点；300000 × 1 = 300000 = 30%。
    assert await _evaluate(db, _cmd(instance_id)) is None


async def test_symbol_limit_exceeded_by_one_unit(db: Database) -> None:
    """R10-A2：30.000001% → SYMBOL_MARGIN_LIMIT_RULE。"""
    instance_id = await _seed_instance(db)
    denial = await _evaluate(db, _cmd(instance_id, price="300000.01"))
    assert denial is not None
    assert denial.error_code == mr.SYMBOL_MARGIN_LIMIT_RULE
    assert denial.detail["symbol_margin_after"] == "300000.01"
    assert denial.detail["denominator"] == "1000000"
    assert denial.detail["limits"]["max_symbol_margin_pct"] == "0.3"


async def test_total_limit_exceeded(db: Database) -> None:
    """R10-A3：两品种合计使 total=90.000001% → TOTAL_MARGIN_LIMIT_RULE。"""
    limits = {
        "max_symbol_margin_pct": "1.0",
        "max_total_margin_pct": "0.9",
        "source_version": 1,
        "frozen_at": datetime.now().isoformat(),
    }
    instance_id = await _seed_instance(db, risk_limits=limits)
    await _seed_position(
        db, instance_id, contract="rb2701", symbol="rb", price="2500", quantity="100"
    )
    await _seed_position(
        db, instance_id, contract="m2701", symbol="m", price="300000", quantity="1"
    )
    denial = await _evaluate(db, _cmd(instance_id, price="300000.01"))
    assert denial is not None
    assert denial.error_code == mr.TOTAL_MARGIN_LIMIT_RULE


async def test_total_below_limit_passes(db: Database) -> None:
    """R10-A7：total=89.999999% 放行（不误拒）。"""
    limits = {
        "max_symbol_margin_pct": "1.0",
        "max_total_margin_pct": "0.9",
        "source_version": 1,
        "frozen_at": datetime.now().isoformat(),
    }
    instance_id = await _seed_instance(db, risk_limits=limits)
    await _seed_position(
        db, instance_id, contract="rb2701", symbol="rb", price="2500", quantity="100"
    )
    await _seed_position(
        db, instance_id, contract="m2701", symbol="m", price="300000", quantity="1"
    )
    assert await _evaluate(db, _cmd(instance_id, price="299999.99")) is None


async def test_market_order_without_quote_fails_closed(db: Database) -> None:
    """R10-A4：市价开仓无 md:last → MARGIN_DATA_UNAVAILABLE_RULE。"""
    instance_id = await _seed_instance(db)
    with pytest.raises(mr.RiskDataUnavailable, match="行情快照缺失"):
        await _evaluate(
            db, _cmd(instance_id, price_type=PriceType.MARKET)
        )


async def test_stale_quote_fails_closed(db: Database) -> None:
    """R10-A5：行情超过 120s → MARGIN_DATA_UNAVAILABLE_RULE。"""
    instance_id = await _seed_instance(db)
    stale = {
        "ts": (datetime.now() - timedelta(seconds=121)).isoformat(),
        "last": "300000",
        "contract": "m2701",
    }
    with pytest.raises(mr.RiskDataUnavailable, match="行情快照过期"):
        await _evaluate(
            db,
            _cmd(instance_id, price_type=PriceType.MARKET),
            quote=lambda _s, _c=None: stale,
        )


async def test_quote_contract_mismatch_fails_closed(db: Database) -> None:
    """INV-R10-16：快照合约与委托合约不一致 → 不可用。"""
    instance_id = await _seed_instance(db)
    quote = {
        "ts": datetime.now().isoformat(),
        "last": "300000",
        "contract": "m2705",
    }
    with pytest.raises(mr.RiskDataUnavailable, match="行情合约与委托合约不一致"):
        await _evaluate(
            db,
            _cmd(instance_id, price_type=PriceType.MARKET),
            quote=lambda _s, _c=None: quote,
        )


async def test_instrument_metadata_missing_fails_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-A6：乘数元数据缺失 → MARGIN_DATA_UNAVAILABLE_RULE（保证金率改由 profile）。"""
    instance_id = await _seed_instance(db)

    def _missing(_symbol: str) -> object:
        raise KeyError("no metadata")

    monkeypatch.setattr(mr, "get_instrument", _missing)
    with pytest.raises(mr.RiskDataUnavailable, match="无乘数元数据"):
        await _evaluate(db, _cmd(instance_id))


async def test_close_and_manual_are_exempt(db: Database) -> None:
    """R10-A8/A9：平仓与手工单不评估 R-10。"""
    instance_id = await _seed_instance(db)
    assert (
        await _evaluate(db, _cmd(instance_id, price="9999999", offset=Offset.CLOSE))
        is None
    )
    assert (
        await _evaluate(db, _cmd("manual", price="9999999", account_id=1))
        is None
    )


async def test_open_inflight_orders_are_counted(db: Database) -> None:
    """§8.2.3：在途 OPEN 未成交剩余量计入占用。"""
    instance_id = await _seed_instance(db)
    await _seed_open_order(
        db,
        instance_id,
        contract="m2701",
        symbol="m",
        price="200000",
        quantity="1",
        order_id="o-inflight",
    )
    denial = await _evaluate(db, _cmd(instance_id, price="100000.01"))
    assert denial is not None
    assert denial.error_code == mr.SYMBOL_MARGIN_LIMIT_RULE


async def test_symbol_aggregates_across_contracts(db: Database) -> None:
    """INV-R10-5：单品种按 symbol 跨合约聚合（换月旧/新合约合并）。"""
    instance_id = await _seed_instance(db)
    await _seed_position(
        db, instance_id, contract="m2612", symbol="m", price="150000", quantity="1"
    )
    denial = await _evaluate(
        db, _cmd(instance_id, contract="m2701", price="150000.01")
    )
    assert denial is not None
    assert denial.error_code == mr.SYMBOL_MARGIN_LIMIT_RULE


async def test_long_short_are_not_netted(db: Database) -> None:
    """INV-R10-5：多空双边累加，不做净额抵扣。"""
    instance_id = await _seed_instance(db)
    await _seed_position(
        db,
        instance_id,
        contract="m2612",
        symbol="m",
        price="150000",
        quantity="1",
        direction="LONG",
        order_id="o-long",
    )
    await _seed_position(
        db,
        instance_id,
        contract="m2613",
        symbol="m",
        price="150000",
        quantity="1",
        direction="SHORT",
        order_id="o-short",
    )
    denial = await _evaluate(db, _cmd(instance_id, price="0.01"))
    assert denial is not None
    assert denial.error_code == mr.SYMBOL_MARGIN_LIMIT_RULE


async def test_missing_frozen_config_fails_closed(db: Database) -> None:
    """INV-R10-8：实例未冻结风控配置 → 拒绝 OPEN。"""
    instance_id = await _seed_instance(db)
    async with db.session() as session:
        await session.execute(
            update(models.StrategyInstance)
            .where(models.StrategyInstance.instance_id == instance_id)
            .values(risk_limits=None)
        )
    with pytest.raises(mr.RiskDataUnavailable, match="实例风控配置未冻结"):
        await _evaluate(db, _cmd(instance_id))


async def test_both_limits_closed_allows_without_quote(db: Database) -> None:
    """INV-R10-14：两维度都 null 显式关闭时直接放行（不需行情）。"""
    limits = {
        "max_symbol_margin_pct": None,
        "max_total_margin_pct": None,
        "source_version": 1,
        "frozen_at": datetime.now().isoformat(),
    }
    instance_id = await _seed_instance(db, risk_limits=limits)
    assert (
        await _evaluate(db, _cmd(instance_id, price_type=PriceType.MARKET)) is None
    )


async def test_multiple_instances_are_not_mixed(db: Database) -> None:
    """R10-A14 / INV-R10-15：同账号 A 实例超限不影响 B 实例（按实例归因）。"""
    small = await _seed_instance(db, capital_slice=Decimal("1000000"))
    large = await _seed_instance(db, capital_slice=Decimal("2000000"))
    denial = await _evaluate(db, _cmd(small, price="300000.01"))
    assert denial is not None
    assert denial.error_code == mr.SYMBOL_MARGIN_LIMIT_RULE
    assert await _evaluate(db, _cmd(large, price="300000.01")) is None


# ---------------------------------------------------------------- RC-D 成本档案
async def test_missing_cost_profile_fails_closed(db: Database) -> None:
    """W-RC-C10：缺 profile 拒绝（不回落到 registry 近似值）。"""
    instance_id = await _seed_instance(db, cost_profiles=())
    with pytest.raises(mr.RiskDataUnavailable, match="适用的成本配置"):
        await _evaluate(db, _cmd(instance_id, symbol="rb", contract="rb2701"))


async def test_profile_margin_rate_replaces_registry_estimate(db: Database) -> None:
    """profile 0.20 ≠ registry 0.10：只有 30% 边界用 profile 才成立。"""
    instance_id = await _seed_instance(db)
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.InstrumentCostProfile).where(
                    models.InstrumentCostProfile.symbol == "m"
                )
            )
        ).scalar_one()
        row.margin_exchange_rate = Decimal("0.20")
    # 150000 × 10 × 0.20 = 300000 = 30%（恰好通过）；registry 会让它只有 15%。
    assert await _evaluate(db, _cmd(instance_id, price="150000")) is None
    denial = await _evaluate(db, _cmd(instance_id, price="150000.01"))
    assert denial is not None
    assert denial.error_code == mr.SYMBOL_MARGIN_LIMIT_RULE
    assert denial.detail["margin_rate"] == "0.2"
    assert denial.detail["cost_source"] == "EXCHANGE_DEFAULT"
    assert denial.detail["cost_profile_version"] == 1


async def test_holiday_margin_rate_uses_same_profile(db: Database) -> None:
    """节前最后交易日用交易所节假日率；普通日仍用基础率（回测/实盘同源）。"""
    instance_id = await _seed_instance(db, cost_profiles=())
    await _seed_cost_profile(db, "m", margin_holiday_rate=Decimal("0.20"))
    # 2026-02-13 周五，次日 2026-02-14 周六休市 → 节前最后交易日。
    holiday = datetime(2026, 2, 13, 10, 0)
    denial = await _evaluate(db, _cmd(instance_id, price="150000.01"), now=holiday)
    assert denial is not None
    assert denial.error_code == mr.SYMBOL_MARGIN_LIMIT_RULE
    assert denial.detail["margin_rate"] == "0.2"
    # 2026-02-12 普通日：0.10 × 10 × 300000 = 30% 恰好通过。
    normal = datetime(2026, 2, 12, 10, 0)
    assert await _evaluate(db, _cmd(instance_id, price="300000"), now=normal) is None


async def test_positions_are_scoped_to_command_account(db: Database) -> None:
    """INV-COST-11：R-10 只计委托账号自己的持仓。"""
    limits = {
        "max_symbol_margin_pct": "0.30",
        "max_total_margin_pct": "0.90",
        "source_version": 1,
        "frozen_at": datetime.now().isoformat(),
    }
    instance_id = await _seed_instance(db, risk_limits=limits)
    await _seed_position(
        db,
        instance_id,
        contract="m2701",
        symbol="m",
        price="150000",
        quantity="1",
        account_id=7,
    )
    # 账号 8 看不到账号 7 的 15%，本单 30% 恰好通过。
    assert await _evaluate(db, _cmd(instance_id, account_id=8, price="300000")) is None
    # 账号 7 看到持仓：15% + 15.000001% > 30%。
    denial = await _evaluate(db, _cmd(instance_id, account_id=7, price="150000.01"))
    assert denial is not None
    assert denial.error_code == mr.SYMBOL_MARGIN_LIMIT_RULE


async def test_funds_precheck_takes_conservative_quote_and_reports_drift(
    db: Database,
) -> None:
    """出口预检：保守占用/可用取柜台与本地更严值，偏差只给告警明细。"""
    instance_id = await _seed_instance(db)
    await _seed_position(
        db,
        instance_id,
        contract="m2701",
        symbol="m",
        price="300000",
        quantity="1",
        account_id=7,
    )
    broker = {"Balance": "1000000", "Available": "500000", "CurrMargin": "600000"}
    async with db.session() as session:
        pre = await mr.evaluate_funds_precheck(
            _cmd(instance_id, account_id=7),
            session,
            broker_account=broker,
            quote_payload=_no_quote,
            main_contract=_no_main,
        )
    assert pre is not None
    assert pre.local_margin == Decimal("300000")
    assert pre.broker_curr_margin == Decimal("600000")
    assert pre.conservative_margin == Decimal("600000")  # max
    assert pre.conservative_available == Decimal("400000")  # min(1000000-600000, 500000)
    assert pre.drift_ratio == Decimal("0.5")
    assert pre.drift_detail is not None
    assert pre.drift_detail["broker_source"] == "CTP"
    assert pre.drift_detail["result"] == "WARN"

    # 柜台与本地一致：无偏差、不告警。
    async with db.session() as session:
        aligned = await mr.evaluate_funds_precheck(
            _cmd(instance_id, account_id=7),
            session,
            broker_account={"Balance": "1000000", "Available": "700000", "CurrMargin": "300000"},
            quote_payload=_no_quote,
            main_contract=_no_main,
        )
    assert aligned is not None
    assert aligned.drift_ratio == Decimal("0")
    assert aligned.drift_detail is None


async def test_funds_precheck_local_empty_skips_drift_alert(db: Database) -> None:
    """本地无持仓/在途单、柜台有保证金：不判 100% 偏差（可能是外部终端仓）。"""
    instance_id = await _seed_instance(db)
    async with db.session() as session:
        pre = await mr.evaluate_funds_precheck(
            _cmd(instance_id, account_id=7),
            session,
            broker_account={
                "Balance": "1000000",
                "Available": "500000",
                "CurrMargin": "600000",
            },
            quote_payload=_no_quote,
            main_contract=_no_main,
        )
    assert pre is not None
    assert pre.local_margin == Decimal("0")
    assert pre.local_data_available is False
    assert pre.drift_ratio is None
    assert pre.drift_detail is None  # 不写 P1 噪音
    assert pre.conservative_margin == Decimal("600000")  # 柜台仍为权威


async def test_funds_precheck_scopes_local_data_to_command_account(db: Database) -> None:
    """账号隔离：A 账号持仓不算进 B 账号本地估算，也不产生偏差告警。"""
    instance_id = await _seed_instance(db)
    await _seed_position(
        db,
        instance_id,
        contract="m2701",
        symbol="m",
        price="300000",
        quantity="1",
        account_id=8,
    )
    async with db.session() as session:
        pre = await mr.evaluate_funds_precheck(
            _cmd(instance_id, account_id=7),
            session,
            broker_account={
                "Balance": "1000000",
                "Available": "500000",
                "CurrMargin": "600000",
            },
            quote_payload=_no_quote,
            main_contract=_no_main,
        )
    assert pre is not None
    assert pre.local_data_available is False
    assert pre.local_margin == Decimal("0")
    assert pre.drift_detail is None


async def test_funds_precheck_missing_broker_fields_returns_none(db: Database) -> None:
    """柜台字段缺失/非法：跳过预检，不拿 0 冒充（R-10 结论仍有效）。"""
    instance_id = await _seed_instance(db)
    async with db.session() as session:
        for broker in (
            {"Balance": "1000000", "Available": "500000"},
            {"Balance": "1000000", "CurrMargin": "abc"},
            {"CurrMargin": "600000"},
            {"Balance": "1000000", "CurrMargin": "-1"},
        ):
            assert (
                await mr.evaluate_funds_precheck(
                    _cmd(instance_id, account_id=7),
                    session,
                    broker_account=broker,
                    quote_payload=_no_quote,
                    main_contract=_no_main,
                )
                is None
            )


# ---------------------------------------------------------------- Decimal 有限性
@pytest.mark.parametrize(
    "value", ["0", "-1", "NaN", "Infinity", "-Infinity", None, "abc"]
)
def test_positive_finite_rejects_non_finite_or_non_positive(value: object) -> None:
    with pytest.raises(mr.RiskDataUnavailable):
        mr._positive_finite(value, field="test")


def test_non_negative_finite_allows_zero_but_rejects_invalid() -> None:
    assert mr._non_negative_finite("0", field="test") == Decimal("0")
    for value in ("-1", "NaN", "Infinity"):
        with pytest.raises(mr.RiskDataUnavailable):
            mr._non_negative_finite(value, field="test")


async def test_nan_capital_slice_fails_closed(db: Database) -> None:
    instance_id = await _seed_instance(db, capital_slice=Decimal("NaN"))
    with pytest.raises(mr.RiskDataUnavailable, match="实例资金切片非法"):
        await _evaluate(db, _cmd(instance_id))


async def test_nan_command_quantity_fails_closed(db: Database) -> None:
    instance_id = await _seed_instance(db)
    with pytest.raises(mr.RiskDataUnavailable, match="本次委托数量非法"):
        await _evaluate(db, _cmd(instance_id, quantity="NaN"))


async def test_infinite_limit_price_fails_closed(db: Database) -> None:
    instance_id = await _seed_instance(db)
    with pytest.raises(mr.RiskDataUnavailable, match="本次限价委托价格非法"):
        await _evaluate(db, _cmd(instance_id, price="Infinity"))


async def test_nan_position_avg_price_fails_closed(db: Database) -> None:
    instance_id = await _seed_instance(db)
    await _seed_position(
        db, instance_id, contract="m2612", symbol="m", price="NaN", quantity="1"
    )
    with pytest.raises(mr.RiskDataUnavailable, match="持仓 m2612 均价非法"):
        await _evaluate(db, _cmd(instance_id, price="1"))


@pytest.mark.parametrize("last", ["NaN", "Infinity", "0", "-1"])
async def test_invalid_quote_last_fails_closed(db: Database, last: str) -> None:
    instance_id = await _seed_instance(db)
    quote = {
        "ts": datetime.now().isoformat(),
        "last": last,
        "contract": "m2701",
    }
    with pytest.raises(mr.RiskDataUnavailable, match="行情最新价非法"):
        await _evaluate(
            db,
            _cmd(instance_id, price_type=PriceType.MARKET),
            quote=lambda _s, _c=None: quote,
        )


async def test_nan_instrument_multiplier_fails_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance_id = await _seed_instance(db)
    monkeypatch.setattr(
        mr,
        "get_instrument",
        lambda _symbol: SimpleNamespace(
            multiplier=Decimal("NaN"), margin_rate=Decimal("0.1")
        ),
    )
    with pytest.raises(mr.RiskDataUnavailable, match="乘数非法"):
        await _evaluate(db, _cmd(instance_id))


class _FixedPositionPort:
    """固定持仓端口（替换 execution 实现，验证 risk 侧有限性/零仓逻辑）。"""

    def __init__(self, positions: tuple[PositionSnapshot, ...]) -> None:
        self._positions = positions

    async def instance_positions(self, *_args: object, **_kwargs: object) -> tuple[PositionSnapshot, ...]:
        return self._positions

    async def account_positions(self, *_args: object, **_kwargs: object) -> tuple[PositionSnapshot, ...]:
        return self._positions

    async def account_positions_coalesced(
        self, *_args: object, **_kwargs: object
    ) -> tuple[PositionSnapshot, ...]:
        return self._positions


async def test_nan_position_quantity_fails_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INV-R10-8：NaN 持仓数量不能被 ``> 0`` 静默过滤，必须拒绝 OPEN。"""
    instance_id = await _seed_instance(db)
    nan_position = PositionSnapshot(
        instance_id=instance_id,
        contract="m2612",
        symbol="m",
        direction="LONG",
        quantity=Decimal("NaN"),
        avg_price=Decimal("2500"),
    )
    monkeypatch.setattr(
        risk_ports,
        "_position_read_port",
        _FixedPositionPort((nan_position,)),
    )
    with pytest.raises(mr.RiskDataUnavailable, match="持仓 m2612 数量非法"):
        await _evaluate(db, _cmd(instance_id, price="1"))


async def test_zero_position_is_skipped_without_error(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正常 0 仓显式跳过，不被当作异常；也不计入保证金。"""
    instance_id = await _seed_instance(db)
    zero = PositionSnapshot(
        instance_id=instance_id,
        contract="m2612",
        symbol="m",
        direction="LONG",
        quantity=Decimal("0"),
        avg_price=None,
    )
    monkeypatch.setattr(
        risk_ports,
        "_position_read_port",
        _FixedPositionPort((zero,)),
    )
    # 0 仓 + 本次 300000（恰好 30%）→ 放行；若 0 仓被误判会抛异常。
    assert await _evaluate(db, _cmd(instance_id)) is None
