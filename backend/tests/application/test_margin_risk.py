"""R-10 配置解析与出口评估（W12-C2）。

覆盖 §8.2.2 校验/默认/关闭、§8.2.3 计算模型、§8.2.4 数据新鲜度与
R10-A1..A16 中可由纯后端 pytest 覆盖的矩阵项。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application import margin_risk as mr
from futures_trading.trading.application.dtos import OrderCommand
from futures_trading.trading.application.projections import DerivedPosition, Projection
from futures_trading.trading.domain.model.order import Direction, Offset, PriceType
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
async def _seed_instance(
    db: Database,
    *,
    risk_limits: dict[str, object] | None = None,
    capital_slice: Decimal = CAPITAL,
) -> str:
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
) -> None:
    async with db.session() as session:
        oid = order_id or f"o-{contract}-{direction}"
        order = models.Order(
            order_id=oid,
            idempotency_key=f"k-{oid}",
            instance_id=instance_id,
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
    db: Database, command: OrderCommand, *, quote=_no_quote
) -> mr.MarginDenial | None:
    async with db.session() as session:
        return await mr.evaluate_open_margin(
            command,
            session,
            quote_payload=quote,
            main_contract=_no_main,
        )


# ---------------------------------------------------------------- 评估矩阵
async def test_exact_symbol_limit_passes(db: Database) -> None:
    """R10-A1：单品种占用恰好 30% 通过（严格大于才拒绝）。"""
    instance_id = await _seed_instance(db)
    # m：multiplier 10 × margin_rate 0.10 = 1.0/点；300000 × 1 = 300000 = 30%。
    assert await _evaluate(db, _cmd(instance_id)) is None


async def test_symbol_limit_exceeded_by_one_unit(db: Database) -> None:
    """R10-A2：30.000001% → R10_SYMBOL_MARGIN。"""
    instance_id = await _seed_instance(db)
    denial = await _evaluate(db, _cmd(instance_id, price="300000.01"))
    assert denial is not None
    assert denial.error_code == mr.R10_SYMBOL_MARGIN
    assert denial.detail["symbol_margin_after"] == "300000.01"
    assert denial.detail["denominator"] == "1000000"
    assert denial.detail["limits"]["max_symbol_margin_pct"] == "0.3"


async def test_total_limit_exceeded(db: Database) -> None:
    """R10-A3：两品种合计使 total=90.000001% → R10_TOTAL_MARGIN。"""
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
    assert denial.error_code == mr.R10_TOTAL_MARGIN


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
    """R10-A4：市价开仓无 md:last → R10_DATA_UNAVAILABLE。"""
    instance_id = await _seed_instance(db)
    with pytest.raises(mr.RiskDataUnavailable, match="行情快照缺失"):
        await _evaluate(
            db, _cmd(instance_id, price_type=PriceType.MARKET)
        )


async def test_stale_quote_fails_closed(db: Database) -> None:
    """R10-A5：行情超过 120s → R10_DATA_UNAVAILABLE。"""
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
    """R10-A6：乘数/保证金率缺失 → R10_DATA_UNAVAILABLE。"""
    instance_id = await _seed_instance(db)

    def _missing(_symbol: str) -> object:
        raise KeyError("no metadata")

    monkeypatch.setattr(mr, "get_instrument", _missing)
    with pytest.raises(mr.RiskDataUnavailable, match="无乘数/保证金率元数据"):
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
    assert denial.error_code == mr.R10_SYMBOL_MARGIN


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
    assert denial.error_code == mr.R10_SYMBOL_MARGIN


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
    assert denial.error_code == mr.R10_SYMBOL_MARGIN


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
    assert denial.error_code == mr.R10_SYMBOL_MARGIN
    assert await _evaluate(db, _cmd(large, price="300000.01")) is None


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


async def test_nan_position_quantity_fails_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INV-R10-8：NaN 持仓数量不能被 ``> 0`` 静默过滤，必须拒绝 OPEN。"""
    instance_id = await _seed_instance(db)
    nan_position = DerivedPosition(
        instance_id=instance_id,
        contract="m2612",
        symbol="m",
        direction="LONG",
        quantity=Decimal("NaN"),
        today_quantity=Decimal("NaN"),
        yesterday_quantity=Decimal("0"),
        avg_price=Decimal("2500"),
    )
    monkeypatch.setattr(
        mr,
        "project_trades",
        lambda _trades: Projection(
            positions=(nan_position,), realized_pnl=Decimal("0")
        ),
    )
    with pytest.raises(mr.RiskDataUnavailable, match="持仓 m2612 数量非法"):
        await _evaluate(db, _cmd(instance_id, price="1"))


async def test_zero_position_is_skipped_without_error(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正常 0 仓显式跳过，不被当作异常；也不计入保证金。"""
    instance_id = await _seed_instance(db)
    zero = DerivedPosition(
        instance_id=instance_id,
        contract="m2612",
        symbol="m",
        direction="LONG",
        quantity=Decimal("0"),
        today_quantity=Decimal("0"),
        yesterday_quantity=Decimal("0"),
        avg_price=None,
    )
    monkeypatch.setattr(
        mr,
        "project_trades",
        lambda _trades: Projection(positions=(zero,), realized_pnl=Decimal("0")),
    )
    # 0 仓 + 本次 300000（恰好 30%）→ 放行；若 0 仓被误判会抛异常。
    assert await _evaluate(db, _cmd(instance_id)) is None
