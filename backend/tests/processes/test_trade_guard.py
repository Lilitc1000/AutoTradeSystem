"""TradeGuard 开仓限额（open_*）校验：单笔上限、当日累计、隔离与缺失可观测。

从 ``tests/application/test_contract_master.py`` 拆出以控制既有测试文件体量；
覆盖预检与真实出口共用逻辑、错误码/HTTP 状态、预检不写 attempt、平仓不拦，
以及缺失字段不拒绝但日志与 attempt.detail 记录原因。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.order_contract import Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.trading.application.execution.contract_master import (
    LIFE_TRADING,
    SOURCE_TQ,
    ContractMasterInput,
    upsert_contract_masters,
    validate_open_limits,
)
from futures_trading.trading.application.execution.trade_guard import (
    TradeGuardBlocked,
    TradeGuardService,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.trade_guard import (
    make_command,
    seed_attempt,
    seed_guard_account,
    seed_guard_config,
    seed_user,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 12, 30, 2, 0, tzinfo=UTC)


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


def test_validate_open_limits_bounds_missing_and_market_field() -> None:
    """OPEN 单笔上限按 LIMIT/MARKET 分字段；当日累计；缺失只返回字段名不拒绝。"""
    master = _master(
        open_limit=Decimal("10000"),
        open_max_limit_order_volume=Decimal("1000"),
        open_min_limit_order_volume=Decimal("100"),
        open_max_market_order_volume=Decimal("200"),
        open_min_market_order_volume=Decimal("100"),
    )
    # 边界（含恰等于上限/当日额度）通过；open_min_* 仅入库保留，不在此强制校验。
    assert (
        validate_open_limits(
            master,
            contract="rb2701",
            price_type="LIMIT",
            quantity=Decimal("1000"),
            used_today=Decimal("9000"),
        )
        == []
    )
    assert (
        validate_open_limits(
            master,
            contract="rb2701",
            price_type="LIMIT",
            quantity=Decimal("1"),
            used_today=Decimal("0"),
        )
        == []
    )
    assert (
        validate_open_limits(
            master,
            contract="rb2701",
            price_type="MARKET",
            quantity=Decimal("200"),
            used_today=Decimal("0"),
        )
        == []
    )

    with pytest.raises(TradeGuardBlocked) as exc_info:
        validate_open_limits(
            master,
            contract="rb2701",
            price_type="LIMIT",
            quantity=Decimal("1001"),
            used_today=Decimal("0"),
        )
    assert exc_info.value.code == "CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS"
    assert exc_info.value.http_status == 422
    assert "限价开仓单笔上限" in exc_info.value.message
    assert exc_info.value.context["field"] == "open_max_limit_order_volume"
    assert exc_info.value.context["limit"] == "1000"

    with pytest.raises(TradeGuardBlocked) as exc_info:
        validate_open_limits(
            master,
            contract="rb2701",
            price_type="MARKET",
            quantity=Decimal("201"),
            used_today=Decimal("0"),
        )
    assert exc_info.value.code == "CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS"
    assert exc_info.value.http_status == 422
    assert "市价开仓单笔上限" in exc_info.value.message
    assert exc_info.value.context["field"] == "open_max_market_order_volume"
    assert exc_info.value.context["limit"] == "200"

    with pytest.raises(TradeGuardBlocked) as exc_info:
        validate_open_limits(
            master,
            contract="rb2701",
            price_type="LIMIT",
            quantity=Decimal("1000"),
            used_today=Decimal("9001"),
        )
    assert exc_info.value.code == "CONTRACT_OPEN_LIMIT_EXCEEDED"
    assert exc_info.value.http_status == 409
    assert "当日累计开仓" in exc_info.value.message
    assert exc_info.value.context["open_limit"] == "10000"
    assert exc_info.value.context["used_today"] == "9001"
    assert exc_info.value.context["new_total"] == "10001"

    # 全部缺失：返回缺失字段名，不拒绝（即使数量/累计极大）。
    empty = _master()
    assert validate_open_limits(
        empty,
        contract="rb2701",
        price_type="LIMIT",
        quantity=Decimal("99999"),
        used_today=Decimal("99999"),
    ) == ["open_max_limit_order_volume", "open_limit"]
    assert validate_open_limits(
        empty,
        contract="rb2701",
        price_type="MARKET",
        quantity=Decimal("99999"),
        used_today=Decimal("99999"),
    ) == ["open_max_market_order_volume", "open_limit"]

    # 部分缺失：缺单笔字段仍校验当日累计；缺 open_limit 仍校验单笔。
    daily_only = _master(open_limit=Decimal("5"))
    assert validate_open_limits(
        daily_only,
        contract="rb2701",
        price_type="LIMIT",
        quantity=Decimal("1"),
        used_today=Decimal("0"),
    ) == ["open_max_limit_order_volume"]
    with pytest.raises(TradeGuardBlocked) as exc_info:
        validate_open_limits(
            daily_only,
            contract="rb2701",
            price_type="LIMIT",
            quantity=Decimal("6"),
            used_today=Decimal("0"),
        )
    assert exc_info.value.code == "CONTRACT_OPEN_LIMIT_EXCEEDED"

    single_only = _master(
        open_max_limit_order_volume=Decimal("50"),
        open_max_market_order_volume=Decimal("10"),
    )
    assert validate_open_limits(
        single_only,
        contract="rb2701",
        price_type="LIMIT",
        quantity=Decimal("50"),
        used_today=Decimal("999999"),
    ) == ["open_limit"]
    with pytest.raises(TradeGuardBlocked) as exc_info:
        validate_open_limits(
            single_only,
            contract="rb2701",
            price_type="LIMIT",
            quantity=Decimal("51"),
            used_today=Decimal("0"),
        )
    assert exc_info.value.code == "CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS"


async def test_guard_open_limits_precheck_exit_statuses_isolation_and_missing(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """TradeGuard 预检与出口共用 OPEN 限额：单笔/累计/状态口径/隔离/缺失不拒绝。"""
    user = await seed_user(db)
    other_user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    other_account = await seed_guard_account(db, owner_id=other_user.id)
    relaxed = {
        "max_order_lots": 100000,
        "orders_per_sec_warn": 1000,
        "orders_per_sec_block": 2000,
        "orders_per_day_warn": 5000,
        "orders_per_day_block": 10000,
        "duplicate_warn": 500,
        "duplicate_block": 1000,
    }
    await seed_guard_config(db, account.id, relaxed)
    await seed_guard_config(db, other_account.id, relaxed)

    def _contract(contract: str, **overrides: Any) -> ContractMasterInput:
        values: dict[str, Any] = {
            "exchange": "SHFE",
            "contract": contract,
            "symbol": "rb",
            "expire_date": date(2099, 1, 1),
            "life_phase": LIFE_TRADING,
            "is_trading": True,
            "open_limit": Decimal("10000"),
            "open_max_limit_order_volume": Decimal("1000"),
            "open_min_limit_order_volume": Decimal("100"),
            "open_max_market_order_volume": Decimal("200"),
            "open_min_market_order_volume": Decimal("100"),
        }
        values.update(overrides)
        return ContractMasterInput(**values)

    await upsert_contract_masters(
        db,
        [
            _contract("rb2711"),
            _contract(
                "rb2712",
                open_limit=Decimal("300"),
                open_max_limit_order_volume=Decimal("1000"),
                open_max_market_order_volume=Decimal("200"),
            ),
            _contract("rb2704", open_limit=Decimal("300")),
            _contract("rb2705", open_limit=Decimal("10")),
            _contract("rb2706", open_limit=Decimal("100")),
            _contract(
                "rb2707",
                open_limit=None,
                open_max_limit_order_volume=None,
                open_min_limit_order_volume=None,
                open_max_market_order_volume=None,
                open_min_market_order_volume=None,
            ),
            _contract(
                "rb2708",
                open_limit=Decimal("100"),
                open_max_limit_order_volume=None,
                open_max_market_order_volume=Decimal("20"),
            ),
        ],
        source=SOURCE_TQ,
    )
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)

    async def _expect_blocked(command: OrderCommand, code: str, status: int) -> TradeGuardBlocked:
        with pytest.raises(TradeGuardBlocked) as pre_exc:
            await guard.precheck_order(command)
        assert pre_exc.value.code == code
        assert pre_exc.value.http_status == status
        with pytest.raises(TradeGuardBlocked) as exec_exc:
            await guard.before_order(command)
        assert exec_exc.value.code == code
        assert exec_exc.value.http_status == status
        return exec_exc.value

    async def _attempts(contract: str, account_id: int | None = None) -> list[models.TradeOrderAttempt]:
        statement = select(models.TradeOrderAttempt).where(models.TradeOrderAttempt.contract == contract)
        if account_id is not None:
            statement = statement.where(models.TradeOrderAttempt.account_id == account_id)
        async with db.session() as session:
            return list((await session.execute(statement.order_by(models.TradeOrderAttempt.id))).scalars().all())

    # ---- A. 单笔上限：LIMIT 用 open_max_limit，MARKET 用 open_max_market ----
    # 边界与低于 open_min_* 的合法单通过；预检不写 attempt。
    await guard.precheck_order(
        make_command(account_id=account.id, contract="rb2711", limit_price="3000", quantity="1000")
    )
    await guard.precheck_order(make_command(account_id=account.id, contract="rb2711", limit_price="3000", quantity="1"))
    await guard.precheck_order(
        make_command(
            account_id=account.id,
            contract="rb2711",
            price_type=PriceType.MARKET,
            limit_price=None,
            quantity="200",
        )
    )
    assert await _attempts("rb2711") == []

    limit_exc = await _expect_blocked(
        make_command(account_id=account.id, contract="rb2711", limit_price="3000", quantity="1001"),
        "CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS",
        422,
    )
    assert "限价开仓单笔上限" in limit_exc.message
    assert limit_exc.context["field"] == "open_max_limit_order_volume"
    assert Decimal(limit_exc.context["limit"]) == Decimal("1000")

    market_exc = await _expect_blocked(
        make_command(
            account_id=account.id,
            contract="rb2711",
            price_type=PriceType.MARKET,
            limit_price=None,
            quantity="201",
        ),
        "CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS",
        422,
    )
    assert "市价开仓单笔上限" in market_exc.message
    assert market_exc.context["field"] == "open_max_market_order_volume"
    assert Decimal(market_exc.context["limit"]) == Decimal("200")
    assert await _attempts("rb2711") == []  # 被拒单不写 attempt

    # ---- B. 当日累计：PENDING/SUBMITTED/UNKNOWN 均计入，NOT_SENT 不在本表状态 ----
    for status in ("PENDING", "SUBMITTED", "UNKNOWN"):
        await seed_attempt(
            db,
            account_id=account.id,
            status=status,
            trading_day=NOW,
            contract="rb2712",
            quantity="100",
            price_type="LIMIT",
        )
    daily_before = len(await _attempts("rb2712", account.id))
    daily_cmd = make_command(account_id=account.id, contract="rb2712", limit_price="3000", quantity="1")
    daily_exc = await _expect_blocked(daily_cmd, "CONTRACT_OPEN_LIMIT_EXCEEDED", 409)
    assert "当日累计开仓" in daily_exc.message
    assert Decimal(daily_exc.context["open_limit"]) == Decimal("300")
    assert Decimal(daily_exc.context["used_today"]) == Decimal("300")
    assert Decimal(daily_exc.context["new_total"]) == Decimal("301")
    # 预检/被拒的出口单均不新增 attempt（仍只有 3 条种子累计记录）。
    assert daily_before == 3
    assert len(await _attempts("rb2712", account.id)) == 3

    # ---- C. 边界/预检不写 attempt、平仓不拦且不计入 OPEN 累计、账号/合约隔离 ----
    assert await _attempts("rb2704") == []
    await guard.precheck_order(
        make_command(account_id=account.id, contract="rb2704", limit_price="3000", quantity="300")
    )
    assert await _attempts("rb2704") == []  # 预检不写 attempt

    close_id = await guard.before_order(
        make_command(
            account_id=account.id,
            contract="rb2704",
            offset=Offset.CLOSE,
            limit_price="3000",
            quantity="500",
        )
    )
    assert close_id.startswith(f"ORDER:{account.id}:")
    # 平仓 attempt 不占 OPEN 当日额度：OPEN 300 手仍可预检通过。
    await guard.precheck_order(
        make_command(account_id=account.id, contract="rb2704", limit_price="3000", quantity="300")
    )
    open_id = await guard.before_order(
        make_command(account_id=account.id, contract="rb2704", limit_price="3000", quantity="300")
    )
    open_attempts = await _attempts("rb2704", account.id)
    assert [attempt.attempt_id for attempt in open_attempts] == [close_id, open_id]
    assert [attempt.offset for attempt in open_attempts] == ["CLOSE", "OPEN"]
    assert open_attempts[1].detail["open_limit_missing"] == []
    assert open_attempts[1].detail["precheck"] is False

    boundary_exc = await _expect_blocked(
        make_command(account_id=account.id, contract="rb2704", limit_price="3000", quantity="1"),
        "CONTRACT_OPEN_LIMIT_EXCEEDED",
        409,
    )
    assert Decimal(boundary_exc.context["used_today"]) == Decimal("300")
    assert Decimal(boundary_exc.context["new_total"]) == Decimal("301")

    # 不同账号同合约互不累计。
    await guard.precheck_order(
        make_command(account_id=other_account.id, contract="rb2704", limit_price="3000", quantity="1")
    )
    # 同账号不同合约互不累计。
    await guard.precheck_order(
        make_command(account_id=account.id, contract="rb2705", limit_price="3000", quantity="10")
    )

    # ---- D. 跨交易日不累计（前一日 100 手不占今日 rb2706 的 100 手额度） ----
    prior = datetime(2026, 12, 29, 2, 0, tzinfo=UTC)
    await seed_attempt(
        db,
        account_id=account.id,
        status="SUBMITTED",
        submitted_at=prior,
        trading_day=prior,
        contract="rb2706",
        quantity="100",
        price_type="LIMIT",
    )
    await guard.precheck_order(
        make_command(account_id=account.id, contract="rb2706", limit_price="3000", quantity="100")
    )
    await _expect_blocked(
        make_command(account_id=account.id, contract="rb2706", limit_price="3000", quantity="101"),
        "CONTRACT_OPEN_LIMIT_EXCEEDED",
        409,
    )

    # ---- E. 缺失字段不拒绝，但日志与 attempt.detail 记录缺失原因 ----
    caplog.clear()
    with caplog.at_level("WARNING", logger="futures_trading.trading.application.execution.trade_guard"):
        await guard.precheck_order(
            make_command(account_id=account.id, contract="rb2707", limit_price="3000", quantity="1")
        )
    assert "open_max_limit_order_volume" in caplog.text and "open_limit" in caplog.text

    caplog.clear()
    with caplog.at_level("WARNING", logger="futures_trading.trading.application.execution.trade_guard"):
        missing_id = await guard.before_order(
            make_command(account_id=account.id, contract="rb2707", limit_price="3000", quantity="1")
        )
    assert "open_max_limit_order_volume" in caplog.text and "open_limit" in caplog.text
    missing_attempts = await _attempts("rb2707", account.id)
    assert [attempt.attempt_id for attempt in missing_attempts] == [missing_id]
    assert missing_attempts[0].detail["open_limit_missing"] == [
        "open_max_limit_order_volume",
        "open_limit",
    ]

    caplog.clear()
    with caplog.at_level("WARNING", logger="futures_trading.trading.application.execution.trade_guard"):
        await guard.precheck_order(
            make_command(
                account_id=account.id,
                contract="rb2707",
                price_type=PriceType.MARKET,
                limit_price=None,
                quantity="1",
            )
        )
    assert "open_max_market_order_volume" in caplog.text and "open_limit" in caplog.text

    # 部分缺失：缺单笔字段仍按 open_limit 拦累计；缺 open_limit 仍按单笔字段拦。
    caplog.clear()
    with caplog.at_level("WARNING", logger="futures_trading.trading.application.execution.trade_guard"):
        await guard.precheck_order(
            make_command(account_id=account.id, contract="rb2708", limit_price="3000", quantity="50")
        )
    assert "open_max_limit_order_volume" in caplog.text
    assert "open_max_market_order_volume" not in caplog.text
    await _expect_blocked(
        make_command(account_id=account.id, contract="rb2708", limit_price="3000", quantity="101"),
        "CONTRACT_OPEN_LIMIT_EXCEEDED",
        409,
    )
