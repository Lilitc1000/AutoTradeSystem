"""RollPolicy 领域契约测试：归属、执行时点、缩量、保护单价差与阻断。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.types import Quantity
from futures_trading.trading.domain.model.signal import Direction
from futures_trading.trading.domain.roll_policy import (
    REASON_BUCKET_MISMATCH,
    REASON_COST_UNKNOWN,
    REASON_NO_ROLLABLE_QTY,
    REASON_OWNERSHIP_INCONSISTENT,
    REASON_PROTECTIVE_ACTIVE,
    REASON_PROTECTIVE_DIRECTION_MISMATCH,
    REASON_PROTECTIVE_PRICE_INVALID,
    REASON_PROTECTIVE_QTY_EXCEEDS_OWNERSHIP,
    REASON_QUOTE_UNAVAILABLE,
    REASON_REDUCED_BY_POSITION_LIMIT,
    ROLL_LEG_GROUP_MANUAL,
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_OFFSET_CLOSE,
    ROLL_OFFSET_CLOSE_TODAY,
    ROLL_OFFSET_CLOSE_YESTERDAY,
    ROLL_STATUS_MANUAL_REQUIRED,
    ROLL_STATUS_WAITING_EXEC_BAR,
    CloseLegPlan,
    ProtectiveSpec,
    RollInput,
    RollPolicy,
    migrate_trigger_price,
)


def q(value: str) -> Quantity:
    return Quantity(Decimal(value))


def make_input(**overrides: object) -> RollInput:
    defaults: dict[str, object] = {
        "symbol": "rb",
        "old_contract": "rb2701",
        "new_contract": "rb2705",
        "direction": Direction.LONG,
        "net_qty": q("5"),
        "strategy_qty": q("5"),
        "manual_qty": q("0"),
        "today_qty": q("2"),
        "yesterday_qty": q("3"),
        "position_cap_remaining": q("10"),
        "cost_basis_price": Decimal("3000"),
        "broker_avg_price": Decimal("3000"),
        "quote_ready": True,
    }
    defaults.update(overrides)
    return RollInput(**defaults)  # type: ignore[arg-type]


def protective(**overrides: object) -> ProtectiveSpec:
    defaults: dict[str, object] = {
        "protective_id": "po-old-1",
        "kind": "STOP_LOSS",
        "trigger_price": Decimal("2900"),
        "trigger_when": "LTE",
        "quantity": q("5"),
        "position_direction": Direction.LONG,
        "instance_id": "inst-1",
        "oco_group": "oco-old",
    }
    defaults.update(overrides)
    return ProtectiveSpec(**defaults)  # type: ignore[arg-type]


POLICY = RollPolicy()


class TestOwnershipAndExecutionTiming:
    def test_strategy_position_at_1630_waits_for_exec_bar(self) -> None:
        # 16:30 收盘后行情不可执行是正常态：只生成计划，不生成任何下单动作。
        decision = POLICY.decide(make_input(quote_ready=False))

        assert decision.initial_status == ROLL_STATUS_WAITING_EXEC_BAR
        assert decision.deferred is True
        assert decision.executable is False
        assert decision.manual_required is False
        assert decision.blocked_reasons == (REASON_QUOTE_UNAVAILABLE,)
        assert decision.planned_qty == q("5")
        assert decision.close_qty == q("5")
        assert decision.open_qty == q("5")

    def test_quote_ready_marks_decision_executable(self) -> None:
        decision = POLICY.decide(make_input())

        assert decision.executable is True
        assert decision.deferred is False
        assert decision.initial_status == ROLL_STATUS_WAITING_EXEC_BAR

    def test_strategy_buckets_split_today_and_yesterday(self) -> None:
        decision = POLICY.decide(make_input(today_qty=q("2"), yesterday_qty=q("3")))

        assert decision.close_legs == (
            CloseLegPlan(ROLL_OFFSET_CLOSE_TODAY, q("2")),
            CloseLegPlan(ROLL_OFFSET_CLOSE_YESTERDAY, q("3")),
        )
        assert decision.open_legs[0].leg_group == ROLL_LEG_GROUP_STRATEGY

    def test_non_shfe_close_leg_is_single_generic_close(self) -> None:
        # DCE/CZCE/CFFEX/GFEX 只有通用平仓：发 CLOSE_TODAY 会被 CTP 映射为
        # SHFE 专用 offset='3' 拒单（设计 §2，与 projections.split_close_plans 同口径）。
        decision = POLICY.decide(
            make_input(net_qty=q("5"), strategy_qty=q("5"), today_qty=q("2"), yesterday_qty=q("3"), shfe_like=False)
        )

        assert decision.close_legs == (CloseLegPlan(ROLL_OFFSET_CLOSE, q("5")),)

    def test_missing_exchange_metadata_fails_closed_to_shfe_split(self) -> None:
        # 元数据缺失按 SHFE 类处理：宁可多拆今昨，也不得对 SHFE 今仓发通用 CLOSE。
        decision = POLICY.decide(make_input(today_qty=q("2"), yesterday_qty=q("3"), shfe_like=None))

        assert [leg.offset for leg in decision.close_legs] == [
            ROLL_OFFSET_CLOSE_TODAY,
            ROLL_OFFSET_CLOSE_YESTERDAY,
        ]

    def test_manual_and_external_with_broker_avg_are_included(self) -> None:
        decision = POLICY.decide(
            make_input(
                net_qty=q("8"),
                strategy_qty=q("0"),
                manual_qty=q("8"),
                external_qty=q("3"),
                today_qty=q("0"),
                yesterday_qty=q("8"),
                broker_avg_price=Decimal("3010"),
            )
        )

        assert decision.manual_required is False
        assert decision.manual_followup is False
        assert decision.planned_qty == q("8")
        assert decision.open_qty == q("8")
        assert decision.cost_basis_source == "BROKER_AVG"
        assert [leg.leg_group for leg in decision.open_legs] == [ROLL_LEG_GROUP_MANUAL]

    def test_external_without_broker_avg_is_cost_unknown_and_not_migrated(self) -> None:
        decision = POLICY.decide(
            make_input(
                net_qty=q("8"),
                strategy_qty=q("0"),
                manual_qty=q("8"),
                external_qty=q("3"),
                today_qty=q("0"),
                yesterday_qty=q("8"),
                broker_avg_price=None,
            )
        )

        assert REASON_COST_UNKNOWN in decision.blocked_reasons
        assert decision.cost_unknown_qty == q("3")
        # 已知均价的 5 手仍可自动迁移；缺均价部分保留在旧合约等人工。
        assert decision.planned_qty == q("5")
        assert decision.close_qty == q("5")
        assert decision.executable is True
        assert decision.manual_required is False
        assert decision.manual_followup is True


class TestQuantityConservationAndCap:
    def test_over_cap_reduces_new_only_and_closes_all_old(self) -> None:
        decision = POLICY.decide(
            make_input(
                net_qty=q("10"),
                strategy_qty=q("10"),
                today_qty=q("4"),
                yesterday_qty=q("6"),
                position_cap_remaining=q("4"),
            )
        )

        assert decision.planned_qty == q("10")
        assert decision.close_qty == q("10")
        assert decision.open_qty == q("4")
        assert decision.reduced_qty == q("6")
        assert REASON_REDUCED_BY_POSITION_LIMIT in decision.blocked_reasons
        assert sum(Decimal(leg.quantity) for leg in decision.close_legs) == Decimal("10")

    def test_zero_cap_closes_old_and_opens_nothing(self) -> None:
        decision = POLICY.decide(make_input(position_cap_remaining=q("0")))

        assert decision.close_qty == q("5")
        assert decision.open_qty == q("0")
        assert decision.reduced_qty == q("5")
        assert decision.open_legs == ()
        assert decision.manual_required is False

    def test_no_cap_opens_planned_quantity(self) -> None:
        decision = POLICY.decide(make_input(position_cap_remaining=None))

        assert decision.open_qty == q("5")
        assert decision.reduced_qty == q("0")

    def test_mixed_groups_reduce_manual_first(self) -> None:
        decision = POLICY.decide(
            make_input(
                net_qty=q("10"),
                strategy_qty=q("6"),
                manual_qty=q("4"),
                today_qty=q("0"),
                yesterday_qty=q("10"),
                position_cap_remaining=q("8"),
            )
        )

        by_group = {leg.leg_group: leg.quantity for leg in decision.open_legs}
        assert by_group == {ROLL_LEG_GROUP_STRATEGY: q("6"), ROLL_LEG_GROUP_MANUAL: q("2")}
        assert decision.reduced_qty == q("2")


class TestProtectiveMigration:
    def test_mixed_groups_use_ownership_and_broker_avg_cost_basis(self) -> None:
        # 混合仓：策略组基准价取 OWNERSHIP；MANUAL 组含系统外仓时取柜台均价
        # （设计 §5/§8），不得两组共用同一 cost_basis_price。
        decision = POLICY.decide(
            make_input(
                net_qty=q("10"),
                strategy_qty=q("6"),
                manual_qty=q("4"),
                external_qty=q("2"),
                today_qty=q("0"),
                yesterday_qty=q("10"),
                cost_basis_price=Decimal("3000"),
                broker_avg_price=Decimal("3100"),
                protectives=(
                    protective(protective_id="po-strat", quantity=q("6"), trigger_price=Decimal("2950")),
                    protective(
                        protective_id="po-manual",
                        quantity=q("4"),
                        trigger_price=Decimal("3000"),
                        instance_id=None,
                        oco_group=None,
                    ),
                ),
            )
        )

        by_id = {plan.protective_id: plan for plan in decision.protective_plans}
        assert by_id["po-strat"].cost_basis_price == Decimal("3000")
        assert by_id["po-strat"].cost_basis_source == "OWNERSHIP"
        assert by_id["po-manual"].cost_basis_price == Decimal("3100")
        assert by_id["po-manual"].cost_basis_source == "BROKER_AVG"
        # 各自按本组基准价算价差：策略 -50、MANUAL -100；新均价 3100 → 新止损 3000。
        assert by_id["po-strat"].price_delta == Decimal("-50")
        assert by_id["po-manual"].price_delta == Decimal("-100")
        assert by_id["po-manual"].resolve(Decimal("3100"), tick_size=Decimal("1")).price == Decimal("3000")

    def test_manual_group_cost_basis_follows_declared_source(self) -> None:
        # 纯手工组（无系统外仓）腿级基准来源必须跟随调用方声明，与计划级
        # cost_basis_source 一致；不得硬编码 TRADES（RC-G3 修复）。
        decision = POLICY.decide(
            make_input(
                strategy_qty=q("0"),
                manual_qty=q("5"),
                external_qty=q("0"),
                cost_basis_price=Decimal("3000"),
                cost_basis_source="BROKER_AVG",
                broker_avg_price=Decimal("3000"),
                protectives=(
                    protective(
                        quantity=q("5"), instance_id=None, oco_group=None
                    ),
                ),
            )
        )

        assert decision.cost_basis_source == "BROKER_AVG"
        assert decision.protective_plans[0].cost_basis_source == "BROKER_AVG"

    def test_manual_group_cost_basis_defaults_to_trades(self) -> None:
        # 未显式声明来源时保持既有口径：纯手工组按本地成交加权（TRADES）。
        decision = POLICY.decide(
            make_input(
                strategy_qty=q("0"),
                manual_qty=q("5"),
                external_qty=q("0"),
                cost_basis_price=Decimal("3000"),
                broker_avg_price=Decimal("3000"),
                protectives=(
                    protective(
                        quantity=q("5"), instance_id=None, oco_group=None
                    ),
                ),
            )
        )

        assert decision.protective_plans[0].cost_basis_source == "TRADES"

    def test_manual_group_without_broker_avg_blocks_on_cost_unknown(self) -> None:
        decision = POLICY.decide(
            make_input(
                net_qty=q("8"),
                strategy_qty=q("0"),
                manual_qty=q("8"),
                external_qty=q("3"),
                today_qty=q("0"),
                yesterday_qty=q("8"),
                broker_avg_price=None,
                protectives=(
                    protective(protective_id="po-manual", quantity=q("5"), instance_id=None),
                ),
            )
        )

        assert REASON_COST_UNKNOWN in decision.blocked_reasons
        assert decision.manual_required is True
        assert decision.protective_plans == ()
        assert decision.protective_cancel_ids == ()

    def test_long_stop_migrates_by_price_delta(self) -> None:
        decision = POLICY.decide(make_input(protectives=(protective(),)))

        plan = decision.protective_plans[0]
        assert plan.price_delta == Decimal("-100")
        result = plan.resolve(Decimal("3100"), tick_size=Decimal("1"))
        assert result.reason is None
        assert result.price == Decimal("3000")

    def test_short_stop_migrates_by_price_delta(self) -> None:
        decision = POLICY.decide(
            make_input(
                direction=Direction.SHORT,
                protectives=(
                    protective(
                        position_direction=Direction.SHORT,
                        trigger_price=Decimal("3100"),
                        trigger_when="GTE",
                    ),
                ),
            )
        )

        plan = decision.protective_plans[0]
        result = plan.resolve(Decimal("3100"), tick_size=Decimal("1"))
        assert result.reason is None
        assert result.price == Decimal("3200")

    def test_take_profit_uses_same_formula(self) -> None:
        decision = POLICY.decide(
            make_input(
                protectives=(
                    protective(
                        kind="TAKE_PROFIT",
                        trigger_price=Decimal("3150"),
                        trigger_when="GTE",
                    ),
                )
            )
        )

        result = decision.protective_plans[0].resolve(Decimal("3100"), tick_size=Decimal("1"))
        assert result.price == Decimal("3250")

    def test_trigger_price_is_tick_aligned(self) -> None:
        result = migrate_trigger_price(
            old_trigger_price=Decimal("2900"),
            old_cost_basis_price=Decimal("3000"),
            new_fill_avg=Decimal("3100.3"),
            kind="STOP_LOSS",
            position_direction=Direction.LONG,
            tick_size=Decimal("0.5"),
        )

        assert result.reason is None
        assert result.price == Decimal("3000.5")

    def test_trigger_crossing_new_avg_is_rejected(self) -> None:
        # 旧多头止损价高于旧仓基准价（异常单），价差迁移后穿越新均价 → 不迁移。
        result = migrate_trigger_price(
            old_trigger_price=Decimal("3010"),
            old_cost_basis_price=Decimal("3000"),
            new_fill_avg=Decimal("3100"),
            kind="STOP_LOSS",
            position_direction=Direction.LONG,
            tick_size=Decimal("1"),
        )

        assert result.price is None
        assert result.reason == REASON_PROTECTIVE_PRICE_INVALID

    def test_exchange_price_validator_can_reject(self) -> None:
        result = migrate_trigger_price(
            old_trigger_price=Decimal("2900"),
            old_cost_basis_price=Decimal("3000"),
            new_fill_avg=Decimal("3100"),
            kind="STOP_LOSS",
            position_direction=Direction.LONG,
            tick_size=Decimal("1"),
            price_validator=lambda price: price <= Decimal("2999"),
        )

        assert result.price is None
        assert result.reason == REASON_PROTECTIVE_PRICE_INVALID

    def test_protective_quantity_truncates_to_new_open(self) -> None:
        decision = POLICY.decide(
            make_input(
                position_cap_remaining=q("3"),
                protectives=(protective(),),
            )
        )

        assert decision.protective_plans[0].quantity == q("3")

    def test_protective_quantity_over_ownership_blocks(self) -> None:
        decision = POLICY.decide(
            make_input(
                net_qty=q("3"),
                strategy_qty=q("3"),
                today_qty=q("0"),
                yesterday_qty=q("3"),
                protectives=(protective(quantity=q("4")),),
            )
        )

        assert REASON_PROTECTIVE_QTY_EXCEEDS_OWNERSHIP in decision.blocked_reasons
        assert decision.manual_required is True
        assert decision.initial_status == ROLL_STATUS_MANUAL_REQUIRED
        assert decision.protective_plans == ()
        # 硬阻断时旧仓不动，禁止撤旧保护单（否则 MANUAL_REQUIRED 后裸仓）。
        assert decision.protective_cancel_ids == ()

    def test_triggered_protective_defers_whole_round(self) -> None:
        decision = POLICY.decide(make_input(protectives=(protective(status="TRIGGERED"),)))

        assert REASON_PROTECTIVE_ACTIVE in decision.blocked_reasons
        assert decision.deferred is True
        assert decision.executable is False
        assert decision.manual_required is False
        assert decision.protective_cancel_ids == ("po-old-1",)
        assert decision.protective_plans == ()

    def test_protective_direction_mismatch_blocks(self) -> None:
        decision = POLICY.decide(make_input(protectives=(protective(position_direction=Direction.SHORT),)))

        assert REASON_PROTECTIVE_DIRECTION_MISMATCH in decision.blocked_reasons
        assert decision.manual_required is True

    def test_missing_cost_basis_blocks_protective_migration(self) -> None:
        decision = POLICY.decide(
            make_input(
                cost_basis_price=None,
                broker_avg_price=None,
                protectives=(protective(),),
            )
        )

        assert REASON_COST_UNKNOWN in decision.blocked_reasons
        assert decision.manual_required is True


class TestBlockedReasons:
    def test_ownership_exceeding_broker_net_blocks(self) -> None:
        decision = POLICY.decide(
            make_input(net_qty=q("3"), strategy_qty=q("4"), today_qty=q("0"), yesterday_qty=q("3"))
        )

        assert REASON_OWNERSHIP_INCONSISTENT in decision.blocked_reasons
        assert decision.manual_required is True
        assert decision.initial_status == ROLL_STATUS_MANUAL_REQUIRED
        assert decision.close_legs == ()

    def test_bucket_sum_mismatch_blocks(self) -> None:
        decision = POLICY.decide(make_input(today_qty=q("1"), yesterday_qty=q("1")))

        assert REASON_BUCKET_MISMATCH in decision.blocked_reasons
        assert decision.manual_required is True

    def test_unexplained_gap_between_ownership_and_net_blocks(self) -> None:
        # 差额 2 手既非手工仓也未标为系统外仓（external=0）：归属数据不一致，转人工。
        decision = POLICY.decide(
            make_input(net_qty=q("5"), strategy_qty=q("3"), today_qty=q("2"), yesterday_qty=q("3"))
        )

        assert REASON_OWNERSHIP_INCONSISTENT in decision.blocked_reasons
        assert decision.manual_required is True
        assert decision.initial_status == ROLL_STATUS_MANUAL_REQUIRED
        assert decision.close_legs == ()

    def test_no_rollable_quantity_blocks(self) -> None:
        decision = POLICY.decide(
            make_input(
                net_qty=q("3"),
                strategy_qty=q("0"),
                manual_qty=q("3"),
                external_qty=q("3"),
                today_qty=q("0"),
                yesterday_qty=q("3"),
                broker_avg_price=None,
            )
        )

        assert REASON_COST_UNKNOWN in decision.blocked_reasons
        assert REASON_NO_ROLLABLE_QTY in decision.blocked_reasons
        assert decision.manual_required is True
        assert decision.planned_qty == q("0")

    def test_invalid_input_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="old_contract"):
            make_input(new_contract="rb2701")
        with pytest.raises(ValidationError, match="external_qty"):
            make_input(manual_qty=q("1"), external_qty=q("2"))
        with pytest.raises(ValidationError, match="max_attempts"):
            RollPolicy(max_attempts=0)
