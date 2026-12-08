"""IR 回测换月：RollPolicy 注入、ownership/保护单价差迁移、报告与经典引擎一致。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy.backtest.engine import (
    BacktestConfig,
    BacktestEngine,
)
from futures_trading.trading.application.strategy.backtest.ir_backtest import (
    IrBacktestConfig,
    IrBacktestEngine,
    IrBacktestResult,
    build_ir_report,
)
from futures_trading.trading.application.strategy.live.strategy_ir_runtime import IrRuntime
from futures_trading.trading.domain.model.order import Offset, Order, PriceType
from futures_trading.trading.domain.model.signal import Direction
from futures_trading.trading.domain.model.strategy import StrategyType
from futures_trading.trading.domain.service.cost_model import CostModel
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.infrastructure.backtest.backtest_broker import BacktestBroker
from futures_trading.trading.infrastructure.backtest.market_data import BacktestMarketData
from tests.support.cost import bucket_cost_model, legacy_cost_model

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
ROLL_TS = BASE + timedelta(minutes=20)


def _bar(
    symbol: str,
    minutes: int,
    ts: datetime,
    price: str,
    *,
    contract: str,
) -> Bar:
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
        contract=contract,
    )


def _execution_bars() -> list[Bar]:
    rows: list[Bar] = []
    for index in range(40):
        contract = "rb2510" if index < 20 else "rb2605"
        price = "3500" if index < 20 else "3600"
        rows.append(
            _bar(
                "rb",
                1,
                BASE + timedelta(minutes=index),
                price,
                contract=contract,
            )
        )
    return rows


def _plan() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "规则 s1",
                "summary": "换月测试",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _ir(
    *,
    actions: list[dict[str, Any]] | None = None,
    cmp: str = "GT",
    right: str = "0",
    lots: int = 1,
    universe: list[str] | None = None,
    risk: dict[str, Any] | None = None,
    state_machine: dict[str, Any] | None = None,
    cooldown: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "id": "s1",
        "timeframes": ["15m"],
        "evaluate_on": ["15m"],
        "conditions": {
            "op": "CMP",
            "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
            "cmp": cmp,
            "right": {"kind": "CONST", "value": right},
        },
        "actions": actions
        if actions is not None
        else [{"type": "OPEN", "direction": "LONG", "lots": lots}],
        "execution": {"mode": "next_open"},
        "cooldown": cooldown
        or {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
        "params": {},
    }
    if state_machine is not None:
        rule["state_machine"] = state_machine
    ir: dict[str, Any] = {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": universe or ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [rule],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }
    if risk is not None:
        ir["risk"] = risk
    return ir


def _roll_book() -> RollBook:
    return RollBook(
        {
            "rb": [
                RollEvent(
                    symbol="rb",
                    ts=ROLL_TS,
                    old_contract="rb2510",
                    new_contract="rb2605",
                    old_price=Decimal("3500"),
                    new_price=Decimal("3600"),
                    source="l7_l8",
                    verified=True,
                )
            ]
        }
    )


def _run_ir(
    *,
    actions: list[dict[str, Any]] | None = None,
    cmp: str = "GT",
    right: str = "0",
    roll_mode: str = "auto",
    lots: int = 1,
    risk: dict[str, Any] | None = None,
    state_machine: dict[str, Any] | None = None,
    cooldown: dict[str, Any] | None = None,
    evaluation_bars: list[Bar] | None = None,
    position_cap: str | None = None,
    cost_model: CostModel | None = None,
    roll_book: RollBook | None = None,
) -> tuple[IrRuntime, IrBacktestResult]:
    plan = _plan()
    ir = validate_ir(
        _ir(
            actions=actions,
            cmp=cmp,
            right=right,
            lots=lots,
            risk=risk,
            state_machine=state_machine,
            cooldown=cooldown,
        ),
        plan=plan,
    ).normalized_ir
    bars = {
        ("rb", "15m"): evaluation_bars
        or [
            _bar("rb", 15, BASE, "3500", contract="rb2510"),
        ],
        ("rb", "1m"): _execution_bars(),
    }
    runtime = IrRuntime(
        instance_id="ir-roll",
        ir=ir,
        plan=plan,
        bars=bars,
        instruments={"rb": get_instrument("rb")},
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        cost_model=cost_model or legacy_cost_model(),
        position_cap_per_symbol=(
            Quantity(Decimal(position_cap)) if position_cap is not None else None
        ),
    )
    result = IrBacktestEngine(
        runtime,
        bars,
        roll_book=roll_book or _roll_book(),
        roll_mode=roll_mode,
    ).run()
    return runtime, result


def _classic_engine() -> BacktestEngine:
    """经典引擎（R-11.13 起由 RollBook 事件驱动，成交落在归一标签 rb9999）。"""
    instrument = get_instrument("rb")
    bars = [
        _bar("rb", 1, bar.ts, str(bar.close), contract="rb9999")
        for bar in _execution_bars()
    ]
    engine = BacktestEngine(
        BacktestConfig(
            strategy_type=StrategyType.TREND_ATR,
            universe=("rb",),
            params={},
            cost_model=legacy_cost_model(),
            interval="1m",
            roll_book=_roll_book(),
        ),
        BacktestMarketData({"rb": bars}),
        BacktestBroker(
            initial_capital=Decimal("1000000"),
            cost_model=legacy_cost_model(),
            instruments={"rb": instrument},
        ),
        {"rb": instrument},
    )
    order = Order(
        order_id="seed-open",
        idempotency_key="seed-open",
        instance_id=engine.instance.instance_id,
        contract="rb9999",
        symbol="rb",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Quantity(Decimal("1")),
        price_type=PriceType.MARKET,
    )
    engine.broker.force_fill(order, order.quantity, Price(Decimal("3500")), BASE)
    engine._fills.apply_fills([order])  # noqa: SLF001 - 测试同步 instance 账本
    return engine


class TestIrRoll:
    def test_auto_roll_migrates_ownership_to_new_contract(self) -> None:
        runtime, result = _run_ir(cost_model=bucket_cost_model())
        assert len(result.roll_events) == 1
        event = result.roll_events[0]
        assert event["status"] == "EXECUTED"
        assert event["old_contract"] == "rb2510"
        assert event["new_contract"] == "rb2605"
        assert event["direction"] == "LONG"
        assert Decimal(str(event["qty"])) == Decimal("1")
        # A2：同日换月平旧按平今 20.01 + 开新 10.01（平今≠平昨 profile）。
        assert Decimal(str(event["cost"])) == Decimal("30.02")
        # 无 IR risk / 实例上限：显式记录来源，不静默当作有上限。
        assert event["position_cap_source"] == "NOT_CONFIGURED"
        # 事件后第一根执行 bar 的 open 成交，不是事件 bar 本身。
        assert event["exec_bar_ts"] == (BASE + timedelta(minutes=21)).isoformat()

        ownership = runtime.ownership["rb"]
        assert ownership.contract == "rb2605"
        assert ownership.remaining_qty == Decimal("1")
        # 开新成交即新仓建立日：否则同日平仓会误判平昨（INV-COST-5）。
        assert ownership.acquired_at == BASE + timedelta(minutes=21)
        assert runtime.trades[-2]["offset"] == "CLOSE"
        assert runtime.trades[-1]["offset"] == "OPEN"
        assert runtime.trades[-1]["contract"] == "rb2605"
        # INV-ROLL-11：平旧不触发普通 FLAT 释放，开新也不重复 ACQUIRED。
        assert [
            event for event in result.events if event.event_type == "OWNERSHIP_RELEASED"
        ] == []
        assert (
            len(
                [
                    event
                    for event in result.events
                    if event.event_type == "OWNERSHIP_ACQUIRED"
                ]
            )
            == 1
        )

        report = build_ir_report(
            config=IrBacktestConfig(
                run_id="ir-roll",
                plan=_plan(),
                ir=validate_ir(_ir(), plan=_plan()).normalized_ir,
            ),
            result=result,
        )
        assert report.config["roll_mode"] == "auto"
        assert len(report.config["roll_events"]) == 1

    def test_roll_mode_none_keeps_contract(self) -> None:
        runtime, result = _run_ir(roll_mode="none")
        assert result.roll_events == []
        assert runtime.ownership["rb"].contract == "rb2510"

    def test_no_position_records_explicit_status(self) -> None:
        # 条件永不成立 → 无持仓，换月不得静默跳过。
        _runtime, result = _run_ir(cmp="GT", right="99999")
        assert result.roll_events[0]["status"] == "NO_POSITION"

    def test_protective_triggers_migrate_by_spread(self) -> None:
        actions = [
            {
                "type": "OPEN",
                "direction": "LONG",
                "lots": 1,
                "stop": {"kind": "FIXED", "value": "100"},
                "take_profit": {"kind": "FIXED", "value": "200"},
            }
        ]
        runtime, result = _run_ir(actions=actions)
        assert result.roll_events[0]["status"] == "EXECUTED"
        migrated = [
            event for event in result.events if event.event_type == "PROTECTION_MIGRATED"
        ]
        assert len(migrated) == 1
        payload = migrated[0].payload
        new_fill_avg = Decimal(str(payload["new_fill_avg"]))
        old_avg = Decimal("3501")  # 旧仓成交价 = 3500 + 1 tick 滑点
        assert Decimal(str(payload["stop_price"])) == new_fill_avg - (
            old_avg - Decimal("3401")
        )
        assert Decimal(str(payload["take_profit_price"])) == new_fill_avg + (
            Decimal("3701") - old_avg
        )
        assert runtime.ownership["rb"].contract == "rb2605"

    def test_two_engines_share_roll_event_bar_and_direction(self) -> None:
        _runtime, ir_result = _run_ir()
        classic_result = _classic_engine().run()

        assert len(ir_result.roll_events) == len(classic_result.roll_events) == 1
        ir_event = ir_result.roll_events[0]
        classic_event = classic_result.roll_events[0]
        assert ir_event["direction"] == classic_event["direction"] == "LONG"
        # 触发口径同源（event.ts <= 收盘），但成交时点不同：经典引擎在「事件所属
        # 交易日首根 bar」按 bar 价即时成交（R-11.13），IR 仍等下一根执行 bar 的 open。
        assert classic_event["exec_bar_ts"] == BASE.isoformat()
        assert ir_event["exec_bar_ts"] == (BASE + timedelta(minutes=21)).isoformat()
        assert Decimal(str(ir_event["qty"])) == Decimal(str(classic_event["qty"]))


def _always_true() -> dict[str, Any]:
    return {
        "op": "CMP",
        "left": {"kind": "CONST", "value": "1"},
        "cmp": "GT",
        "right": {"kind": "CONST", "value": "0"},
    }


def _open_then_close_machine() -> dict[str, Any]:
    """FLAT→IN_POSITION 开多，下一次评估 IN_POSITION→FLAT 平仓。"""
    cond = _always_true()
    return {
        "initial": "FLAT",
        "states": {
            "FLAT": {
                "on": [
                    {
                        "to": "IN_POSITION",
                        "when": cond,
                        "actions": [
                            {"type": "OPEN", "direction": "LONG", "lots": 1}
                        ],
                    }
                ]
            },
            "IN_POSITION": {
                "on": [
                    {
                        "to": "FLAT",
                        "when": cond,
                        "actions": [{"type": "CLOSE", "scope": "rule"}],
                    }
                ]
            },
        },
    }


class TestIrRollOwnershipAndCooldown:
    def test_roll_does_not_write_close_cooldown(self) -> None:
        """换月平旧不写 cooldown.last_close_index：N 根内策略 CLOSE 不误拦。"""
        evaluation_bars = [
            _bar("rb", 15, BASE, "3500", contract="rb2510"),
            _bar(
                "rb",
                15,
                BASE + timedelta(minutes=15),
                "3600",
                contract="rb2605",
            ),
        ]
        runtime, result = _run_ir(
            actions=[],
            state_machine=_open_then_close_machine(),
            cooldown={"after_open_bars": 0, "after_close_bars": 15, "scope": "all"},
            evaluation_bars=evaluation_bars,
        )
        # 换月按下一根执行 bar 成功成交。
        assert result.roll_events[0]["status"] == "EXECUTED"
        # 换月在 BASE+21 成交（index=21），规则 CLOSE 在 close BASE+30 评估
        # （index=30，相差 9 ≤ 15）。若换月误写 last_close_index，会被拦下。
        closes = [
            trade
            for trade in result.trades
            if trade["contract"] == "rb2605" and trade["offset"] == "CLOSE"
        ]
        assert len(closes) == 1
        assert "rb" not in runtime.ownership

    def test_roll_reduced_by_ir_risk_position_cap(self) -> None:
        """IR risk.max_symbol_margin_pct 反推单品种上限余额并缩量新仓。"""
        # rb：乘数 10、保证金率 0.12；新合约执行 open=3600 → 1 手占用 4320。
        # 100 万资金 × 0.432% = 4320 → 上限 1 手，旧仓 2 手需缩量 1 手。
        runtime, result = _run_ir(
            lots=2, risk={"max_symbol_margin_pct": "0.00432"}
        )
        event = result.roll_events[0]
        assert event["status"] == "EXECUTED"
        assert event["position_cap_source"] == "IR_RISK_MARGIN"
        assert Decimal(str(event["qty"])) == Decimal("2")
        assert Decimal(str(event["close_qty"])) == Decimal("2")
        assert Decimal(str(event["open_qty"])) == Decimal("1")
        assert Decimal(str(event["reduced_qty"])) == Decimal("1")
        assert "ROLL_REDUCED_BY_POSITION_LIMIT" in event["blocked_reasons"]
        ownership = runtime.ownership["rb"]
        assert ownership.contract == "rb2605"
        assert ownership.remaining_qty == Decimal("1")

    def test_roll_reduced_by_explicit_position_cap(self) -> None:
        _runtime, result = _run_ir(lots=2, position_cap="1")
        event = result.roll_events[0]
        assert event["position_cap_source"] == "INSTANCE_RISK_LIMITS"
        assert Decimal(str(event["open_qty"])) == Decimal("1")
        assert Decimal(str(event["reduced_qty"])) == Decimal("1")


def _run_ir_uppercase_czce(
    *,
    cost_model: CostModel | None = None,
) -> tuple[IrRuntime, IrBacktestResult]:
    """B-2 判别力场景：CZCE 大写事件 key（品种 TA / 事件合约 TA2510）。

    与事件文件真实形状一致：symbol 键与 parquet 文件名同为大写 ``TA``，
    但 bar 合约标签是小写身份键（降级路径无 contract_map 时的 parquet
    原始标签）。身份比较必须归一，原始串相等会整笔 CONTRACT_MISMATCH。
    """
    plan = {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["TA"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "规则 s1",
                "summary": "大写事件 key 换月",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }
    ir = validate_ir(
        _ir(lots=1, universe=["TA"]),
        plan=plan,
    ).normalized_ir
    bars = {
        ("TA", "15m"): [_bar("TA", 15, BASE, "5000", contract="ta2510")],
        ("TA", "1m"): [
            _bar(
                "TA",
                1,
                BASE + timedelta(minutes=index),
                "5000" if index < 20 else "5100",
                contract="ta2510" if index < 20 else "ta2605",
            )
            for index in range(40)
        ],
    }
    runtime = IrRuntime(
        instance_id="ir-roll-uppercase",
        ir=ir,
        plan=plan,
        bars=bars,
        instruments={"TA": get_instrument("TA")},
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        cost_model=cost_model or legacy_cost_model(symbol="TA", exchange="CZCE"),
    )
    result = IrBacktestEngine(
        runtime,
        bars,
        roll_book=RollBook(
            {
                "TA": [
                    RollEvent(
                        symbol="TA",
                        ts=ROLL_TS,
                        old_contract="TA2510",
                        new_contract="TA2605",
                        old_price=Decimal("5000"),
                        new_price=Decimal("5100"),
                        source="l7_l8",
                        verified=True,
                    )
                ]
            }
        ),
        roll_mode="auto",
    ).run()
    return runtime, result


class TestIrRollUppercaseKey:
    def test_uppercase_event_key_executes_against_lowercase_bars(self) -> None:
        """大写事件 key（TA2510）必须命中小写 bar 标签持仓（ta2510）。

        旧码 ``ownership.contract != event.old_contract`` 是原始串比较，
        事件大写/bar 小写（contract_map 缺失的降级形态，即 parquet 原始
        标签）整笔换月被误判 CONTRACT_MISMATCH 且不执行。
        """
        runtime, result = _run_ir_uppercase_czce()
        assert len(result.roll_events) == 1
        event = result.roll_events[0]
        assert event["status"] == "EXECUTED"
        assert event["old_contract"] == "TA2510"
        assert event["new_contract"] == "TA2605"
        assert event["direction"] == "LONG"
        # 归属迁移到事件新合约（对外 registry 形态），不残留旧合约标签。
        assert runtime.ownership["TA"].contract == "TA2605"
        assert runtime.ownership["TA"].remaining_qty == Decimal("1")
        assert runtime.trades[-2]["offset"] == "CLOSE"
        assert runtime.trades[-1]["offset"] == "OPEN"
        assert runtime.trades[-1]["contract"] == "TA2605"


class TestIrRollUppercaseEventKeyLowercaseSymbol:
    def test_uppercase_event_file_key_matches_lowercase_user_symbol(self) -> None:
        """事件文件 key 大写 ``RB``、用户 symbol 小写 ``rb``：换月必须命中。

        B-2：``RollBook._key_for`` 已做大小写兜底，但 IR 运行时若用事件对象
        自带的 ``event.symbol``（事件文件原始 key = ``RB``）作为 pending/归属
        索引键，就会与 bar/ownership 的小写身份键 ``rb`` 错配，事件入队后
        ``_apply_pending_rolls(bar.symbol)`` 永远取不到，换月静默不执行。
        """
        book = RollBook(
            {
                "RB": [
                    RollEvent(
                        symbol="RB",
                        ts=ROLL_TS,
                        old_contract="rb2510",
                        new_contract="rb2605",
                        old_price=Decimal("3500"),
                        new_price=Decimal("3600"),
                        source="l7_l8",
                        verified=True,
                    )
                ]
            }
        )
        runtime, result = _run_ir(roll_book=book)

        assert len(result.roll_events) == 1
        event = result.roll_events[0]
        assert event["status"] == "EXECUTED"
        # 报告 symbol 与用户 symbol 同形（小写），不透出事件文件原始大写 key。
        assert event["symbol"] == "rb"
        assert event["old_contract"] == "rb2510"
        assert event["new_contract"] == "rb2605"
        assert runtime.ownership["rb"].contract == "rb2605"
        assert runtime.ownership["rb"].remaining_qty == Decimal("1")
        # 报告三态统计也必须命中：事件数 1、has_symbols 真。
        assert result.roll_event_count == 1
        assert result.roll_has_symbols is True
        assert result.roll_source_present is True
