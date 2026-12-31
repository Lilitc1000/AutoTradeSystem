"""合约主数据服务与 Trade Guard 挂牌/到期/限价校验（真实测试 PG）。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from futures_trading.common.order_contract import Offset, PriceType
from futures_trading.trading.application.execution.contract_master import (
    LIFE_EXPIRED,
    LIFE_PRE_LISTED,
    LIFE_SUSPENDED,
    LIFE_TRADING,
    SOURCE_CTP,
    SOURCE_TQ,
    ContractMasterInput,
    get_contract_master,
    load_contract_master,
    parse_ctp_instrument_row,
    upsert_contract_masters,
    validate_contract_master,
)
from futures_trading.trading.application.execution.trade_guard import TradeGuardBlocked, TradeGuardService
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.trade_guard import make_command, seed_guard_account, seed_user

pytestmark = pytest.mark.db

NOW = datetime(2026, 12, 30, 2, 0, tzinfo=UTC)  # CST 10:00，交易日 2026-12-30
TODAY = date(2026, 12, 30)


def _master(**overrides: object) -> models.ContractMaster:
    values: dict[str, object] = {
        "exchange": "SHFE",
        "contract": "rb2701",
        "symbol": "rb",
        "name": "螺纹钢",
        "tick_size": Decimal("1"),
        "multiplier": Decimal("10"),
        "open_date": date(2020, 1, 1),
        "expire_date": date(2026, 12, 30),
        "life_phase": LIFE_TRADING,
        "is_trading": True,
        "upper_limit": Decimal("3200"),
        "lower_limit": Decimal("3000"),
        "source": "TEST",
    }
    values.update(overrides)
    return models.ContractMaster(**values)


def test_validate_contract_master_listing_and_trading_states() -> None:
    def assert_block(
        master: models.ContractMaster | None, code: str, *, trading_day: date = TODAY
    ) -> TradeGuardBlocked:
        with pytest.raises(TradeGuardBlocked) as exc_info:
            validate_contract_master(
                master,
                contract="rb2701",
                trading_day=trading_day,
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3100"),
            )
        assert exc_info.value.code == code
        return exc_info.value

    missing = assert_block(None, "CONTRACT_NOT_LISTED")
    assert missing.http_status == 422
    assert "未在合约主数据" in missing.message

    not_yet = assert_block(_master(open_date=date(2026, 12, 31)), "CONTRACT_NOT_YET_LISTED")
    assert "尚未上市" in not_yet.message
    assert_block(_master(life_phase=LIFE_PRE_LISTED, open_date=None), "CONTRACT_NOT_YET_LISTED")

    expired = assert_block(_master(expire_date=date(2026, 12, 29)), "CONTRACT_EXPIRED")
    assert "已到期" in expired.message
    # 当日到期仍可交易；上市日当天也可交易。
    validate_contract_master(
        _master(expire_date=TODAY, open_date=TODAY, upper_limit=None, lower_limit=None),
        contract="rb2701",
        trading_day=TODAY,
        quantity=Decimal("1"),
        price_type="LIMIT",
        limit_price=Decimal("3100"),
    )

    not_trading = assert_block(_master(is_trading=False), "CONTRACT_NOT_TRADING")
    assert "不可交易" in not_trading.message
    assert_block(_master(life_phase=LIFE_SUSPENDED), "CONTRACT_NOT_TRADING")
    assert_block(_master(is_trading=None, life_phase=LIFE_EXPIRED), "CONTRACT_NOT_TRADING")
    # 仅由生命周期表达可交易时放行；状态完全缺失/缺到期日 fail-closed。
    validate_contract_master(
        _master(is_trading=None, life_phase=LIFE_TRADING),
        contract="rb2701",
        trading_day=TODAY,
        quantity=Decimal("1"),
        price_type="LIMIT",
        limit_price=Decimal("3100"),
    )
    assert_block(_master(is_trading=None, life_phase=None), "CONTRACT_MASTER_UNAVAILABLE")
    assert_block(_master(expire_date=None), "CONTRACT_MASTER_UNAVAILABLE")


def test_validate_contract_master_limit_bounds_only_for_limit_orders() -> None:
    master = _master(lower_limit=Decimal("3000"), upper_limit=Decimal("3200"))
    # 边界闭区间允许
    for price in ("3000", "3200"):
        validate_contract_master(
            master,
            contract="rb2701",
            trading_day=TODAY,
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal(price),
        )
    for price in ("2999.5", "3200.5"):
        with pytest.raises(TradeGuardBlocked) as exc_info:
            validate_contract_master(
                master,
                contract="rb2701",
                trading_day=TODAY,
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal(price),
            )
        assert exc_info.value.code == "LIMIT_PRICE_OUT_OF_BOUNDS"
        assert exc_info.value.http_status == 422
        assert "涨跌停范围" in exc_info.value.message
    # MARKET 跳过涨跌停；CFFEX 无上下限（None）跳过。
    validate_contract_master(
        master,
        contract="rb2701",
        trading_day=TODAY,
        quantity=Decimal("1"),
        price_type="MARKET",
        limit_price=None,
    )
    validate_contract_master(
        _master(lower_limit=None, upper_limit=None),
        contract="rb2701",
        trading_day=TODAY,
        quantity=Decimal("1"),
        price_type="LIMIT",
        limit_price=Decimal("99999"),
    )


def test_validate_contract_master_limit_order_volume_bounds() -> None:
    master = _master(min_limit_order_volume=2, max_limit_order_volume=500)
    for quantity in ("2", "500"):
        validate_contract_master(
            master,
            contract="rb2701",
            trading_day=TODAY,
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3100"),
        )
    for quantity in ("1", "501"):
        with pytest.raises(TradeGuardBlocked) as exc_info:
            validate_contract_master(
                master,
                contract="rb2701",
                trading_day=TODAY,
                quantity=Decimal(quantity),
                price_type="LIMIT",
                limit_price=Decimal("3100"),
            )
        assert exc_info.value.code == "CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS"
        assert exc_info.value.http_status == 422
        assert "允许范围" in exc_info.value.message
    # MARKET 跳过限价单字段；主数据缺上下限时不额外拦截。
    validate_contract_master(
        master,
        contract="rb2701",
        trading_day=TODAY,
        quantity=Decimal("501"),
        price_type="MARKET",
        limit_price=None,
    )
    validate_contract_master(
        _master(),
        contract="rb2701",
        trading_day=TODAY,
        quantity=Decimal("501"),
        price_type="LIMIT",
        limit_price=Decimal("3100"),
    )


async def test_upsert_merges_sources_without_clearing_and_is_idempotent(db: Database) -> None:
    tq = ContractMasterInput(
        exchange="SHFE",
        contract="rb2711",
        symbol="rb",
        name="螺纹钢TQ",
        tick_size=Decimal("2"),
        multiplier=Decimal("5"),
        expire_date=date(2027, 1, 15),
        life_phase=LIFE_TRADING,
        is_trading=True,
        upper_limit=Decimal("3500"),
        lower_limit=Decimal("3000"),
        max_limit_order_volume=500,
        min_limit_order_volume=1,
        open_limit=Decimal("10000"),
        open_max_limit_order_volume=Decimal("400"),
        open_min_limit_order_volume=Decimal("2"),
        open_max_market_order_volume=Decimal("200"),
        open_min_market_order_volume=Decimal("1"),
        raw={"src": "tq"},
    )
    source_ts = datetime(2026, 12, 30, 1, 0, tzinfo=UTC)
    assert await upsert_contract_masters(db, [tq, tq], source=SOURCE_TQ, source_ts=source_ts) == 1
    row = await get_contract_master(db, "rb", "rb2711")
    assert row is not None
    assert row.source == SOURCE_TQ
    assert row.tick_size == Decimal("2")
    assert row.upper_limit == Decimal("3500") and row.lower_limit == Decimal("3000")
    assert row.expire_date == date(2027, 1, 15)
    assert row.open_limit == Decimal("10000")
    assert row.open_max_limit_order_volume == Decimal("400")
    assert row.open_min_limit_order_volume == Decimal("2")
    assert row.open_max_market_order_volume == Decimal("200")
    assert row.open_min_market_order_volume == Decimal("1")

    ctp = ContractMasterInput(
        exchange="SHFE",
        contract="rb2711",
        symbol="rb",
        name="螺纹钢CTP",
        tick_size=Decimal("1"),
        multiplier=Decimal("10"),
        open_date=date(2020, 1, 1),
        expire_date=date(2027, 1, 20),
        life_phase=LIFE_TRADING,
        is_trading=True,
        margin_rate=Decimal("0.12"),
        max_limit_order_volume=1000,
        raw={"src": "ctp"},
    )
    assert await upsert_contract_masters(db, [ctp], source=SOURCE_CTP) == 1
    async with db.session() as session:
        row = await load_contract_master(session, "rb", "rb2711")
    assert row is not None
    assert row.source == "CTP+TQ"
    assert row.expire_date == date(2027, 1, 20)  # 日期以 CTP 为准
    assert row.open_date == date(2020, 1, 1)
    assert row.tick_size == Decimal("1") and row.multiplier == Decimal("10")
    assert row.name == "螺纹钢CTP"
    assert row.upper_limit == Decimal("3500") and row.lower_limit == Decimal("3000")  # 保留 TQ 涨跌停
    assert row.max_limit_order_volume == 1000
    # CTP 合并不得清空 TQ 开仓限额；旧 max/min 字段与 open_* 列相互独立。
    assert row.open_limit == Decimal("10000")
    assert row.open_max_limit_order_volume == Decimal("400")
    assert row.open_min_limit_order_volume == Decimal("2")
    assert row.open_max_market_order_volume == Decimal("200")
    assert row.open_min_market_order_volume == Decimal("1")
    assert set(row.raw or {}) == {"TQ", "CTP"}

    # 后到的 TQ 不得覆盖 CTP 生命周期/日期/基础参数，但可刷新涨跌停；None 不清空。
    tq_later = ContractMasterInput(
        exchange="SHFE",
        contract="rb2711",
        symbol="rb",
        name="",
        tick_size=Decimal("9"),
        multiplier=Decimal("9"),
        expire_date=date(2030, 1, 1),
        life_phase=LIFE_EXPIRED,
        is_trading=False,
        upper_limit=Decimal("3600"),
        lower_limit=None,
        open_limit=Decimal("8000"),
        open_max_limit_order_volume=Decimal("500"),
        open_min_limit_order_volume=None,
        open_max_market_order_volume=None,
        open_min_market_order_volume=Decimal("3"),
        raw={"src": "tq2"},
    )
    assert await upsert_contract_masters(db, [tq_later], source=SOURCE_TQ) == 1
    row = await get_contract_master(db, "rb", "rb2711")
    assert row is not None
    assert row.source == "CTP+TQ"
    assert row.expire_date == date(2027, 1, 20)
    assert row.life_phase == LIFE_TRADING and row.is_trading is True
    assert row.tick_size == Decimal("1") and row.name == "螺纹钢CTP"
    assert row.upper_limit == Decimal("3600")
    assert row.lower_limit == Decimal("3000")  # None 不清空
    # TQ 刷新非 None 开仓限额；None 保留旧值，不得清空。
    assert row.open_limit == Decimal("8000")
    assert row.open_max_limit_order_volume == Decimal("500")
    assert row.open_min_limit_order_volume == Decimal("2")
    assert row.open_max_market_order_volume == Decimal("200")
    assert row.open_min_market_order_volume == Decimal("3")
    async with db.session() as session:
        count = (
            await session.execute(
                select(func.count(models.ContractMaster.id)).where(models.ContractMaster.contract == "rb2711")
            )
        ).scalar_one()
    assert count == 1

    # CTP 缺省字段可由 TQ 补足；不同 (symbol, contract) 不串行。
    partial_ctp = ContractMasterInput(
        exchange="SHFE",
        contract="rb2702",
        symbol="rb",
        expire_date=None,
        tick_size=None,
        multiplier=None,
        is_trading=True,
        life_phase=LIFE_TRADING,
    )
    await upsert_contract_masters(db, [partial_ctp], source=SOURCE_CTP)
    tq_fill = ContractMasterInput(
        exchange="SHFE",
        contract="rb2702",
        symbol="rb",
        tick_size=Decimal("1"),
        multiplier=Decimal("10"),
        expire_date=date(2027, 2, 15),
        life_phase=LIFE_EXPIRED,
        is_trading=False,
        upper_limit=Decimal("4000"),
        lower_limit=Decimal("3500"),
        open_limit=Decimal("1500"),
        open_max_limit_order_volume=Decimal("300"),
        open_min_limit_order_volume=Decimal("1"),
        open_max_market_order_volume=Decimal("100"),
        open_min_market_order_volume=Decimal("1"),
    )
    await upsert_contract_masters(db, [tq_fill], source=SOURCE_TQ)
    filled = await get_contract_master(db, "rb", "rb2702")
    assert filled is not None
    assert filled.tick_size == Decimal("1") and filled.expire_date == date(2027, 2, 15)
    assert filled.upper_limit == Decimal("4000") and filled.lower_limit == Decimal("3500")
    assert filled.open_limit == Decimal("1500")
    assert filled.open_max_limit_order_volume == Decimal("300")
    assert filled.open_min_limit_order_volume == Decimal("1")
    assert filled.open_max_market_order_volume == Decimal("100")
    assert filled.open_min_market_order_volume == Decimal("1")
    # CTP 已写生命周期时 TQ 只补空缺：expire_date 为空已补，is_trading/life_phase 保持 CTP 值。
    assert filled.life_phase == LIFE_TRADING and filled.is_trading is True


async def test_guard_uses_contract_master_for_precheck_and_real_submit(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    await upsert_contract_masters(
        db,
        [
            ContractMasterInput(
                exchange="SHFE",
                contract="rb2702",
                symbol="rb",
                expire_date=date(2026, 12, 29),
                life_phase=LIFE_TRADING,
                is_trading=True,
            ),
            ContractMasterInput(
                exchange="SHFE",
                contract="rb2703",
                symbol="rb",
                open_date=date(2026, 12, 31),
                expire_date=date(2027, 1, 15),
                life_phase=LIFE_TRADING,
                is_trading=True,
            ),
            ContractMasterInput(
                exchange="SHFE",
                contract="rb2704",
                symbol="rb",
                expire_date=date(2099, 1, 1),
                life_phase=LIFE_SUSPENDED,
                is_trading=False,
            ),
            ContractMasterInput(
                exchange="SHFE",
                contract="rb2705",
                symbol="rb",
                expire_date=date(2099, 1, 1),
                life_phase=LIFE_TRADING,
                is_trading=True,
                lower_limit=Decimal("3000"),
                upper_limit=Decimal("3100"),
                max_limit_order_volume=500,
                min_limit_order_volume=1,
            ),
            ContractMasterInput(
                exchange="SHFE",
                contract="rb2707",
                symbol="rb",
                expire_date=None,
                life_phase=LIFE_TRADING,
                is_trading=True,
            ),
        ],
        source=SOURCE_CTP,
    )
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)

    async def _expect(
        contract: str,
        code: str,
        *,
        offset: Offset = Offset.OPEN,
        price_type: PriceType = PriceType.LIMIT,
        limit_price: str | None = "3050",
        quantity: str = "1",
    ) -> None:
        command = make_command(
            account_id=account.id,
            contract=contract,
            symbol="rb",
            offset=offset,
            price_type=price_type,
            limit_price=limit_price,
            quantity=quantity,
        )
        with pytest.raises(TradeGuardBlocked) as exc_info:
            await guard.precheck_order(command)
        assert exc_info.value.code == code
        with pytest.raises(TradeGuardBlocked) as exc_info:
            await guard.before_order(command)
        assert exc_info.value.code == code

    await _expect("rb2706", "CONTRACT_NOT_LISTED")  # 未挂牌（rb 已注册但主数据缺失）
    await _expect("rb2702", "CONTRACT_EXPIRED")
    await _expect("rb2703", "CONTRACT_NOT_YET_LISTED")
    await _expect("rb2704", "CONTRACT_NOT_TRADING")
    await _expect("rb2707", "CONTRACT_MASTER_UNAVAILABLE")
    await _expect("rb2705", "LIMIT_PRICE_OUT_OF_BOUNDS", limit_price="3101")
    await _expect("rb2705", "CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS", limit_price="3100", quantity="501")
    # 平仓/保护单不豁免合约主数据校验（不可交易合约任何新报单都不到柜台）。
    await _expect("rb2704", "CONTRACT_NOT_TRADING", offset=Offset.CLOSE)
    # 边界放行：限价恰为上下限、MARKET 跳过涨跌停、当日到期可交易。
    await guard.precheck_order(make_command(account_id=account.id, contract="rb2705", symbol="rb", limit_price="3100"))
    await guard.precheck_order(
        make_command(account_id=account.id, contract="rb2705", symbol="rb", limit_price="3100", quantity="500")
    )
    await guard.precheck_order(
        make_command(
            account_id=account.id,
            contract="rb2705",
            symbol="rb",
            price_type=PriceType.MARKET,
            limit_price=None,
        )
    )
    await guard.precheck_order(make_command(account_id=account.id, contract="rb2701", symbol="rb", limit_price="3000"))
    async with db.session() as session:
        attempts = (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one()
    assert attempts == 0  # precheck 不计 attempt；被拒 before_order 也不计
    # 有效单通过真实出口记录 attempt。
    attempt_id = await guard.before_order(
        make_command(account_id=account.id, contract="rb2705", symbol="rb", limit_price="3100")
    )
    assert attempt_id.startswith(f"ORDER:{account.id}:")
    # 已到期仅由 expire_date 判断：rb2701（测试种子 expire=2099）正常通过。
    attempt_id2 = await guard.before_order(
        make_command(account_id=account.id, contract="rb2701", symbol="rb", limit_price="3000")
    )
    assert attempt_id2.startswith(f"ORDER:{account.id}:")
    async with db.session() as session:
        attempts = (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one()
    assert attempts == 2


def test_parse_ctp_instrument_row_maps_fields_and_filters_non_futures() -> None:
    row = {
        "InstrumentID": "rb2705",
        "ExchangeID": "SHFE",
        "ProductID": "rb",
        "ProductClass": "1",
        "InstrumentName": "螺纹钢2705",
        "OpenDate": "20250101",
        "ExpireDate": "20261231",
        "InstLifePhase": "1",
        "IsTrading": "1",
        "PriceTick": "1.0000000000",
        "VolumeMultiple": "10",
        "MaxLimitOrderVolume": "500",
        "MinLimitOrderVolume": "1",
        "LongMarginRatio": "0.12",
    }
    record = parse_ctp_instrument_row(row)
    assert record is not None
    assert (record.exchange, record.contract, record.symbol, record.name) == (
        "SHFE",
        "rb2705",
        "rb",
        "螺纹钢2705",
    )
    assert record.open_date == date(2025, 1, 1)
    assert record.expire_date == date(2026, 12, 31)
    assert record.life_phase == LIFE_TRADING
    assert record.is_trading is True
    assert record.tick_size == Decimal("1.0000000000")
    assert record.multiplier == Decimal("10")
    assert record.max_limit_order_volume == 500 and record.min_limit_order_volume == 1
    assert record.margin_rate == Decimal("0.12")

    # CTP InstrumentID 也统一裸代码（防御性去掉 EXCHANGE. 前缀）。
    prefixed = parse_ctp_instrument_row({**row, "InstrumentID": "SHFE.ag2702", "ProductID": "ag"})
    assert prefixed is not None
    assert prefixed.contract == "ag2702" and prefixed.symbol == "ag" and prefixed.exchange == "SHFE"
    lower_symbol = parse_ctp_instrument_row({**row, "InstrumentID": "SHFE.ag2702", "ProductID": "ag"})
    assert lower_symbol is not None and lower_symbol.contract == "ag2702"

    # 期权/组合非期货：跳过；缺关键字段跳过；IsTrading=0 映射 False；非法日期为 None。
    assert parse_ctp_instrument_row({**row, "ProductClass": "2"}) is None
    assert parse_ctp_instrument_row({**row, "InstrumentID": ""}) is None
    not_trading = parse_ctp_instrument_row({**row, "IsTrading": "0", "InstLifePhase": "2"})
    assert not_trading is not None
    assert not_trading.is_trading is False and not_trading.life_phase == LIFE_SUSPENDED
    bad_dates = parse_ctp_instrument_row({**row, "OpenDate": "bad", "ExpireDate": "20261340"})
    assert bad_dates is not None and bad_dates.open_date is None and bad_dates.expire_date is None
