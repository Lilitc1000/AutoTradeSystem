"""CostModel 领域服务测试：手续费模式/今昨桶、保证金取高与节假日、滑点、fail-closed。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from futures_trading.common.cost_contract import CloseBucket, CommissionMode, CostProfile, SlippageConfig, SlippageMode
from futures_trading.common.errors import CostProfileIncompleteError, ValidationError
from futures_trading.common.order_contract import Direction, Offset
from futures_trading.common.types import ZERO, Price
from futures_trading.trading.domain.errors import CostProfileNotFoundError
from futures_trading.trading.domain.service.cost_model import (
    CostModel,
    cost_model_from_snapshot,
    cost_model_to_snapshot,
    cost_snapshot_hash,
)

TRADE_DATE = date(2026, 1, 6)
MULT = Decimal("10")
PRICE = Decimal("3500")
QTY = Decimal("2")


def make_profile(**overrides: object) -> CostProfile:
    """默认口径：交易所标准 + 0.01 元/手、保证金交易所标准、滑点 NONE。"""
    values: dict[str, object] = {
        "symbol": "rb",
        "effective_from": date(2026, 1, 5),
        "exchange": "SHFE",
        "commission_mode": CommissionMode.PER_LOT,
        "margin_exchange_rate": Decimal("0.12"),
        "open_per_lot": Decimal("3"),
        "open_rate": Decimal("0.0001"),
        "close_per_lot": Decimal("2"),
        "close_rate": Decimal("0.0001"),
        "close_today_per_lot": Decimal("1"),
        "close_today_rate": Decimal("0.0002"),
        "close_yesterday_per_lot": Decimal("2"),
        "close_yesterday_rate": Decimal("0.0001"),
    }
    values.update(overrides)
    return CostProfile(**values)  # type: ignore[arg-type]  # 测试用部分字段 kwargs 构造 CostProfile，mypy 无法确认必填参数


def make_model(profile: CostProfile, **kwargs: object) -> CostModel:
    return CostModel([profile], **kwargs)  # type: ignore[arg-type]  # 测试用部分字段 kwargs 构造 CostModel，mypy 无法确认必填参数


class TestCommissionModes:
    def test_per_lot_adds_default_broker_fee(self) -> None:
        model = make_model(make_profile())
        fee = model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        # 3 元/手 × 2 手 + 0.01 元/手 × 2 手
        assert fee == Decimal("6.02")
        assert isinstance(fee, Decimal)

    def test_by_notional_computes_notional_before_broker_fee(self) -> None:
        model = make_model(make_profile(commission_mode=CommissionMode.BY_NOTIONAL))
        fee = model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        # 成交额 3500 × 10 × 2 = 70000；70000 × 0.0001 + 0.01 × 2
        assert fee == Decimal("7.02")

    def test_per_lot_plus_notional_sums_both_then_broker_fee(self) -> None:
        model = make_model(
            make_profile(
                commission_mode=CommissionMode.PER_LOT_PLUS_NOTIONAL,
                open_per_lot=Decimal("1"),
                open_rate=Decimal("0.0001"),
            )
        )
        fee = model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        # 1 × 2 + 70000 × 0.0001 + 0.01 × 2
        assert fee == Decimal("9.02")

    def test_min_commission_applies_after_exchange_and_broker_fee(self) -> None:
        model = make_model(make_profile(open_per_lot=Decimal("1"), min_commission_per_order=Decimal("5")))
        fee = model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        # 1 × 2 + 0.02 = 2.02 < 5，取最低手续费
        assert fee == Decimal("5")

    def test_by_notional_keeps_decimal_precision(self) -> None:
        model = make_model(make_profile(commission_mode=CommissionMode.BY_NOTIONAL, open_rate=Decimal("0.000023")))
        fee = model.commission(
            Offset.OPEN,
            None,
            Decimal("3512.5"),
            Decimal("3"),
            MULT,
            symbol="rb",
            trade_date=TRADE_DATE,
        )
        # 105375 × 0.000023 = 2.423625；加 0.03
        assert fee == Decimal("2.453625")

    def test_broker_rate_adds_on_notional(self) -> None:
        model = make_model(make_profile(commission_mode=CommissionMode.BY_NOTIONAL, broker_rate=Decimal("0.00001")))
        fee = model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        # 7 + 0.02 + 70000 × 0.00001
        assert fee == Decimal("7.72")


class TestCloseBuckets:
    def test_open_close_today_close_yesterday_use_own_rates(self) -> None:
        model = make_model(make_profile())
        common = {"symbol": "rb", "trade_date": TRADE_DATE}
        assert model.commission(Offset.OPEN, None, PRICE, QTY, MULT, **common) == Decimal("6.02")
        assert model.commission(Offset.CLOSE_TODAY, None, PRICE, QTY, MULT, **common) == Decimal("2.02")
        assert model.commission(Offset.CLOSE_YESTERDAY, None, PRICE, QTY, MULT, **common) == Decimal("4.02")

    def test_generic_close_requires_bucket(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(CostProfileIncompleteError, match="close_bucket"):
            model.commission(Offset.CLOSE, None, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)

    def test_generic_close_uses_bucket_rates(self) -> None:
        model = make_model(make_profile())
        today = model.commission(Offset.CLOSE, CloseBucket.TODAY, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        yesterday = model.commission(
            Offset.CLOSE, CloseBucket.YESTERDAY, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE
        )
        assert today == Decimal("2.02")
        assert yesterday == Decimal("4.02")

    def test_string_bucket_is_coerced(self) -> None:
        model = make_model(make_profile())
        common = {"symbol": "rb", "trade_date": TRADE_DATE}
        assert model.commission(Offset.CLOSE, "TODAY", PRICE, QTY, MULT, **common) == Decimal("2.02")
        assert model.commission(Offset.CLOSE, "YESTERDAY", PRICE, QTY, MULT, **common) == Decimal("4.02")

    def test_invalid_string_bucket_fails_closed(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(ValidationError, match="close_bucket"):
            model.commission(Offset.CLOSE, "TOMORROW", PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)

    def test_missing_close_today_bucket_fails_closed(self) -> None:
        model = make_model(make_profile(close_today_per_lot=None, close_today_rate=None))
        with pytest.raises(CostProfileIncompleteError, match="close_today_per_lot"):
            model.commission(Offset.CLOSE_TODAY, None, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)

    def test_missing_close_yesterday_rate_fails_closed_for_notional_mode(self) -> None:
        model = make_model(
            make_profile(
                commission_mode=CommissionMode.BY_NOTIONAL,
                close_yesterday_rate=None,
            )
        )
        with pytest.raises(CostProfileIncompleteError, match="close_yesterday_rate"):
            model.commission(Offset.CLOSE_YESTERDAY, None, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)

    def test_conflicting_bucket_is_rejected(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(ValidationError, match="冲突"):
            model.commission(
                Offset.CLOSE_TODAY,
                CloseBucket.YESTERDAY,
                PRICE,
                QTY,
                MULT,
                symbol="rb",
                trade_date=TRADE_DATE,
            )

    def test_conflicting_string_bucket_is_rejected_without_attribute_error(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(ValidationError, match="冲突"):
            model.commission(Offset.CLOSE_TODAY, "YESTERDAY", PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        with pytest.raises(ValidationError, match="冲突"):
            model.commission(Offset.CLOSE_YESTERDAY, "TODAY", PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)


# W-RC-C01：四种 offset × 三种 mode 的数值矩阵（成交额 3500×10×2=70000，券商加收 0.02）
COMMISSION_MATRIX = [
    (CommissionMode.PER_LOT, Offset.OPEN, None, "6.02"),
    (CommissionMode.PER_LOT, Offset.CLOSE, CloseBucket.TODAY, "2.02"),
    (CommissionMode.PER_LOT, Offset.CLOSE, CloseBucket.YESTERDAY, "4.02"),
    (CommissionMode.PER_LOT, Offset.CLOSE_TODAY, None, "2.02"),
    (CommissionMode.PER_LOT, Offset.CLOSE_YESTERDAY, None, "4.02"),
    (CommissionMode.BY_NOTIONAL, Offset.OPEN, None, "7.02"),
    (CommissionMode.BY_NOTIONAL, Offset.CLOSE, CloseBucket.TODAY, "14.02"),
    (CommissionMode.BY_NOTIONAL, Offset.CLOSE, CloseBucket.YESTERDAY, "7.02"),
    (CommissionMode.BY_NOTIONAL, Offset.CLOSE_TODAY, None, "14.02"),
    (CommissionMode.BY_NOTIONAL, Offset.CLOSE_YESTERDAY, None, "7.02"),
    (CommissionMode.PER_LOT_PLUS_NOTIONAL, Offset.OPEN, None, "13.02"),
    (CommissionMode.PER_LOT_PLUS_NOTIONAL, Offset.CLOSE, CloseBucket.TODAY, "16.02"),
    (CommissionMode.PER_LOT_PLUS_NOTIONAL, Offset.CLOSE, CloseBucket.YESTERDAY, "11.02"),
    (CommissionMode.PER_LOT_PLUS_NOTIONAL, Offset.CLOSE_TODAY, None, "16.02"),
    (CommissionMode.PER_LOT_PLUS_NOTIONAL, Offset.CLOSE_YESTERDAY, None, "11.02"),
]


class TestCommissionMatrix:
    @pytest.mark.parametrize(("mode", "offset", "bucket", "expected"), COMMISSION_MATRIX)
    def test_offset_and_mode_matrix(
        self, mode: CommissionMode, offset: Offset, bucket: CloseBucket | None, expected: str
    ) -> None:
        model = make_model(make_profile(commission_mode=mode))
        fee = model.commission(offset, bucket, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        assert fee == Decimal(expected)

    @pytest.mark.parametrize("mode", list(CommissionMode))
    @pytest.mark.parametrize(
        ("offset", "bucket"),
        [
            (Offset.OPEN, None),
            (Offset.CLOSE, CloseBucket.TODAY),
            (Offset.CLOSE, CloseBucket.YESTERDAY),
            (Offset.CLOSE_TODAY, None),
            (Offset.CLOSE_YESTERDAY, None),
        ],
    )
    def test_min_commission_applies_across_modes(
        self, mode: CommissionMode, offset: Offset, bucket: CloseBucket | None
    ) -> None:
        profile = make_profile(
            commission_mode=mode,
            open_per_lot=ZERO,
            open_rate=ZERO,
            close_today_per_lot=ZERO,
            close_today_rate=ZERO,
            close_yesterday_per_lot=ZERO,
            close_yesterday_rate=ZERO,
            broker_per_lot_fee=ZERO,
            min_commission_per_order=Decimal("5"),
        )
        model = make_model(profile)
        fee = model.commission(offset, bucket, PRICE, QTY, MULT, symbol="rb", trade_date=TRADE_DATE)
        assert fee == Decimal("5")


class TestMargin:
    def test_broker_empty_uses_exchange_rate(self) -> None:
        model = make_model(make_profile())
        margin = model.margin_required(PRICE, QTY, MULT, TRADE_DATE, symbol="rb")
        # 3500 × 10 × 2 × 0.12
        assert margin == Decimal("8400")

    def test_takes_max_of_exchange_and_broker(self) -> None:
        model = make_model(make_profile(margin_broker_rate=Decimal("0.15")))
        margin = model.margin_required(PRICE, QTY, MULT, TRADE_DATE, symbol="rb")
        assert margin == Decimal("10500")

    def test_broker_below_exchange_is_ignored(self) -> None:
        model = make_model(make_profile(margin_broker_rate=Decimal("0.10")))
        margin = model.margin_required(PRICE, QTY, MULT, TRADE_DATE, symbol="rb")
        assert margin == Decimal("8400")

    def test_holiday_rate_overrides_on_holiday_session(self) -> None:
        model = make_model(
            make_profile(margin_holiday_rate=Decimal("0.2")),
            holiday_margin_day=lambda day: day == TRADE_DATE,
        )
        margin = model.margin_required(PRICE, QTY, MULT, TRADE_DATE, symbol="rb")
        assert margin == Decimal("14000")

    def test_holiday_multiplier_applies_when_exchange_rule_is_multiple(self) -> None:
        model = make_model(
            make_profile(margin_holiday_multiplier=Decimal("1.5")),
            holiday_margin_day=lambda day: day == TRADE_DATE,
        )
        margin = model.margin_required(PRICE, QTY, MULT, TRADE_DATE, symbol="rb")
        # 0.12 × 1.5 = 0.18
        assert margin == Decimal("12600")

    def test_normal_day_does_not_use_holiday_rate(self) -> None:
        model = make_model(
            make_profile(margin_holiday_rate=Decimal("0.2")),
            holiday_margin_day=lambda _day: False,
        )
        margin = model.margin_required(PRICE, QTY, MULT, TRADE_DATE, symbol="rb")
        assert margin == Decimal("8400")

    def test_holiday_config_without_calendar_fails_closed(self) -> None:
        model = make_model(make_profile(margin_holiday_rate=Decimal("0.2")))
        with pytest.raises(CostProfileIncompleteError, match="交易日历"):
            model.margin_required(PRICE, QTY, MULT, TRADE_DATE, symbol="rb")


class TestSlippage:
    def test_default_is_none(self) -> None:
        model = make_model(make_profile())
        assert model.slippage.mode is SlippageMode.NONE
        assert model.slippage.value == Decimal("0")
        assert model.slippage_price(Price(Decimal("3500")), Direction.LONG, Decimal("1")) == Decimal("3500")

    def test_ticks_move_against_direction(self) -> None:
        model = make_model(make_profile(), slippage=SlippageConfig(mode=SlippageMode.TICKS, value=Decimal("2")))
        assert model.slippage_price(Price(Decimal("3500")), Direction.LONG, Decimal("1")) == Decimal("3502")
        assert model.slippage_price(Price(Decimal("3500")), Direction.SHORT, Decimal("1")) == Decimal("3498")

    def test_bps_moves_against_direction_and_aligns_to_tick(self) -> None:
        model = make_model(make_profile(), slippage=SlippageConfig(mode=SlippageMode.BPS, value=Decimal("10")))
        # 3500 × 10 bps = 3.5；tick=1：买价向上取整 3504、卖价向下取整 3496
        assert model.slippage_price(Price(Decimal("3500")), Direction.LONG, Decimal("1")) == Decimal("3504")
        assert model.slippage_price(Price(Decimal("3500")), Direction.SHORT, Decimal("1")) == Decimal("3496")

    def test_bps_aligns_to_fractional_tick(self) -> None:
        model = make_model(make_profile(), slippage=SlippageConfig(mode=SlippageMode.BPS, value=Decimal("10")))
        assert model.slippage_price(Price(Decimal("3500")), Direction.LONG, Decimal("0.5")) == Decimal("3503.5")
        assert model.slippage_price(Price(Decimal("3500")), Direction.SHORT, Decimal("0.5")) == Decimal("3496.5")

    def test_none_with_value_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="NONE"):
            SlippageConfig(mode=SlippageMode.NONE, value=Decimal("1"))

    def test_non_positive_tick_size_is_rejected(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(ValidationError, match="tick_size"):
            model.slippage_price(Price(Decimal("3500")), Direction.LONG, Decimal("0"))

    def test_float_intended_is_rejected(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(ValidationError, match="intended"):
            model.slippage_price(3500.0, Direction.LONG, Decimal("1"))  # type: ignore[arg-type]  # 测试故意传 float 价格或数量，验证 Decimal 约束

    def test_float_tick_size_is_rejected(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(ValidationError, match="tick_size"):
            model.slippage_price(Price(Decimal("3500")), Direction.LONG, 1.0)  # type: ignore[arg-type]  # 测试故意传 float 价格或数量，验证 Decimal 约束

    def test_non_integer_ticks_value_is_rejected(self) -> None:
        model = make_model(make_profile(), slippage=SlippageConfig(mode=SlippageMode.TICKS, value=Decimal("1.5")))
        with pytest.raises(ValidationError, match="整数"):
            model.slippage_price(Price(Decimal("3500")), Direction.LONG, Decimal("1"))

    def test_non_positive_reference_price_is_rejected(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(ValidationError, match="成交价"):
            model.slippage_price(Price(ZERO), Direction.LONG, Decimal("1"))

    def test_ticks_cannot_push_price_to_non_positive(self) -> None:
        model = make_model(make_profile(), slippage=SlippageConfig(mode=SlippageMode.TICKS, value=Decimal("4000")))
        with pytest.raises(ValidationError, match="成交价"):
            model.slippage_price(Price(Decimal("3500")), Direction.SHORT, Decimal("1"))

    def test_bps_extreme_value_cannot_return_negative_price(self) -> None:
        model = make_model(make_profile(), slippage=SlippageConfig(mode=SlippageMode.BPS, value=Decimal("20000")))
        with pytest.raises(ValidationError, match="成交价"):
            model.slippage_price(Price(Decimal("3500")), Direction.SHORT, Decimal("1"))


class TestVersionResolution:
    def test_latest_effective_version_wins_on_boundary(self) -> None:
        old = make_profile(effective_from=date(2026, 1, 5), open_per_lot=Decimal("3"))
        new = make_profile(effective_from=date(2026, 2, 2), open_per_lot=Decimal("5"))
        model = CostModel([old, new])

        before = model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="rb", trade_date=date(2026, 2, 1))
        on_boundary = model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="rb", trade_date=date(2026, 2, 2))
        assert before == Decimal("6.02")
        assert on_boundary == Decimal("10.02")

    def test_resolve_profile_returns_latest(self) -> None:
        old = make_profile(effective_from=date(2026, 1, 5))
        new = make_profile(effective_from=date(2026, 2, 2), version=2)
        model = CostModel([old, new])
        assert model.resolve_profile("rb", date(2026, 3, 1)) is new
        assert model.resolve_profile("rb", date(2026, 1, 5)) is old

    def test_missing_profile_fails_closed(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(CostProfileNotFoundError, match="ag"):
            model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="ag", trade_date=TRADE_DATE)

    def test_date_before_first_version_fails_closed(self) -> None:
        model = make_model(make_profile(effective_from=date(2026, 1, 5)))
        with pytest.raises(CostProfileNotFoundError, match="rb"):
            model.resolve_profile("rb", date(2026, 1, 2))

    def test_duplicate_symbol_and_effective_from_is_rejected(self) -> None:
        duplicate = make_profile()
        with pytest.raises(ValidationError, match="重复"):
            CostModel([duplicate, duplicate])


class TestIncompleteProfile:
    def test_missing_exchange_margin_rate_is_incomplete(self) -> None:
        with pytest.raises(CostProfileIncompleteError, match="margin_exchange_rate"):
            make_profile(margin_exchange_rate=None)

    def test_trade_date_is_required_for_commission(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(TypeError):
            model.commission(Offset.OPEN, None, PRICE, QTY, MULT, symbol="rb")  # type: ignore[call-arg]  # 测试故意传多余关键字 symbol，验证运行时拒绝

    def test_trade_date_is_required_for_margin(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(TypeError):
            model.margin_required(PRICE, QTY, MULT, symbol="rb")  # type: ignore[call-arg]  # 测试故意传多余关键字 symbol，验证运行时拒绝

    def test_missing_multiplier_fails_closed(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(CostProfileIncompleteError, match="multiplier"):
            model.commission(Offset.OPEN, None, PRICE, QTY, None, symbol="rb", trade_date=TRADE_DATE)

    def test_missing_multiplier_on_margin_fails_closed(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(CostProfileIncompleteError, match="multiplier"):
            model.margin_required(PRICE, QTY, None, TRADE_DATE, symbol="rb")

    def test_non_positive_quantity_is_rejected(self) -> None:
        model = make_model(make_profile())
        with pytest.raises(ValidationError, match="quantity"):
            model.commission(Offset.OPEN, None, PRICE, Decimal("0"), MULT, symbol="rb", trade_date=TRADE_DATE)


class TestSnapshot:
    def test_roundtrip_preserves_profiles_and_slippage(self) -> None:
        model = make_model(
            make_profile(),
            slippage=SlippageConfig(mode=SlippageMode.TICKS, value=Decimal("2")),
        )
        restored = cost_model_from_snapshot(cost_model_to_snapshot(model))
        assert restored.profiles == model.profiles
        assert restored.slippage == model.slippage

    def test_hash_is_stable_and_changes_with_parameters(self) -> None:
        model = make_model(make_profile())
        assert cost_snapshot_hash(model) == cost_snapshot_hash(make_model(make_profile()))
        changed = make_model(make_profile(open_per_lot=Decimal("9")))
        assert cost_snapshot_hash(model) != cost_snapshot_hash(changed)

    def test_snapshot_missing_field_fails_closed(self) -> None:
        payload = cost_model_to_snapshot(make_model(make_profile()))
        profiles = payload["profiles"]
        assert isinstance(profiles, list)
        profiles[0].pop("margin_exchange_rate")
        with pytest.raises(ValidationError, match="margin_exchange_rate"):
            cost_model_from_snapshot(payload)
