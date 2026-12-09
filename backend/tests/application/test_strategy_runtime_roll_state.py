"""B-4：换月后策略实例状态同步（CODE 回测内核 strategy_runtime）。

覆盖设计 §2 的 5 项状态、§3 旧合约活价的两个删除分支、INV-B4-3 换月根
无单根跳变、§1 收口 B（真实月份合约单向自愈），以及 live/IR 侧的
「无旧合约价缓存」回归锁（只断言，不改代码）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.roll import (
    RollBook,
    RollEvent,
    RollVerdict,
)
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestConfig,
    MultiPeriodBacktestEngine,
    build_strategy_report,
)
from futures_trading.trading.application.strategy.live.strategy_ir_runtime import IrRuntime
from futures_trading.trading.application.strategy.live.strategy_runtime import (
    RISK_ROLL_OLD_PRICE_RETAINED,
    StrategyRuntime,
)
from futures_trading.trading.domain.model.order import Order
from futures_trading.trading.domain.model.position import Position
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from tests.support.cost import legacy_cost_model

CODE = """
from futures_trading.strategy_sdk import Bar, Context, Strategy


class Demo(Strategy):
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        return None
"""

TS = datetime(2026, 1, 5, 9, tzinfo=UTC)

# CZCE 端到端：真实事件 2024-12-16 TA501→TA505（data/roll_events_validated.json），
# 行情合约按 parquet 归一为小写 ta501/ta505。
TA_CODE = """
from futures_trading.strategy_sdk import Bar, Context, Strategy


class Demo(Strategy):
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        if ctx.position("TA") is None:
            ctx.buy("TA", reason="entry")
"""

TA_TS = datetime(2024, 12, 16, 9, tzinfo=UTC)
TA_OLD = "ta501"
TA_NEW = "ta505"
TA_OLD_PRICE = "4812"
TA_NEW_PRICE = "4910"


def _runtime(symbol: str = "rb", exchange: str = "SHFE") -> StrategyRuntime:
    return StrategyRuntime(
        instance_id="si-roll-state",
        strategy_code=CODE,
        params={},
        subscriptions=[{"symbol": symbol, "interval": "15m"}],
        mode="BACKTEST",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state={},
        cost_model=legacy_cost_model(symbol=symbol, exchange=exchange),
    )


def _open(
    runtime: StrategyRuntime,
    symbol: str,
    contract: str,
    price: str,
    quantity: str = "10",
) -> None:
    """开一笔真实持仓（走 broker 撮合 + runtime 记账，与实盘路径同构）。

    contract 与生产路径一样先归一为内部身份键（strip+小写）：broker/instance
    的持仓桶必须同形，否则 roll 只能平掉其中一份。
    """
    contract = contract.strip().lower()
    order = Order(
        order_id=f"OPEN-{contract}",
        idempotency_key=f"open:{contract}",
        instance_id=runtime.instance_id,
        contract=contract,
        symbol=symbol,
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Quantity(Decimal(quantity)),
        price_type=PriceType.LIMIT,
        limit_price=Price(Decimal(price)),
    )
    assert runtime.broker is not None
    runtime.broker.force_fill(
        order, Quantity(Decimal(quantity)), Price(Decimal(price)), TS
    )
    runtime._apply_fills([order])  # noqa: SLF001 - 复用真实成交记账路径


def _ir_runtime() -> IrRuntime:
    """最小 IR 运行时（只用于活价缓存口径的运行期断言）。"""
    plan: dict[str, object] = {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "s1",
                "summary": "s1",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }
    ir: dict[str, object] = {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "enabled": True,
                "symbols": None,
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {
                    "after_open_bars": 0,
                    "after_close_bars": 0,
                    "scope": "entry",
                },
                "params": {},
            }
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }
    normalized = validate_ir(ir, plan=plan).normalized_ir
    return IrRuntime(
        instance_id="ir-last-prices",
        ir=normalized,
        plan=plan,
        bars={},
        instruments={"rb": get_instrument("rb")},
        initial_capital=Decimal("1000000"),
    )


def _roll_event(
    symbol: str,
    old_contract: str,
    new_contract: str,
    old_price: str,
    new_price: str,
) -> RollEvent:
    return RollEvent(
        symbol=symbol,
        ts=TS,
        old_contract=old_contract,
        new_contract=new_contract,
        old_price=Decimal(old_price),
        new_price=Decimal(new_price),
        verified=True,
        validation="ok",
    )


def _hold_verdict(
    runtime: StrategyRuntime, symbol: str, direction: Direction = Direction.LONG
) -> None:
    """B-6：预置「最近信号 bar 同向持有」裁决，让 roll 走 EXECUTED 双腿分支。

    本文件测的是 B-4 状态刷新（两分支共享），预置裁决只为复现正常回测里
    「信号 bar 已更新缓存」的前置状态；缺失/超时分支由 B-6 新用例覆盖。
    """
    seq = runtime._verdict_seq.get(symbol, 0)  # noqa: SLF001
    runtime._last_verdict[symbol] = RollVerdict(  # noqa: SLF001
        "HOLD", direction, TS, seq
    )


class TestRollStateSync:
    def test_roll_position_refreshes_all_five_state_items(self) -> None:
        runtime = _runtime()
        _open(runtime, "rb", "rb2501", "3280")
        _hold_verdict(runtime, "rb")
        # 换月前的活价：symbol 键=上一根旧合约收盘，旧合约键=同一价位。
        runtime._last_prices["rb"] = Price(Decimal("3280"))  # noqa: SLF001
        runtime._last_prices["rb2501"] = Price(Decimal("3280"))  # noqa: SLF001

        roll_result = runtime.roll_position(
            _roll_event("rb", "rb2501", "rb2505", "3270", "3330")
        )

        assert roll_result.handled == 1
        assert roll_result.close_only is False
        # ① 品种合约指向新合约
        assert runtime.instruments["rb"].contract == "rb2505"
        # ② pipeline 与 instruments 是同一对象（禁止分叉）
        assert runtime.pipeline._instruments["rb"] is runtime.instruments["rb"]  # noqa: SLF001
        # ③ 新合约反查表（CZCE 小写靠它，不靠剥数字）
        assert runtime._contract_symbols["rb2505"] == "rb"  # noqa: SLF001
        # ④ 新合约活价 = 事件开新价
        assert runtime._last_prices["rb2505"] == Price(Decimal("3330"))  # noqa: SLF001
        # ⑤ 旧合约活价已删除（无活仓）
        assert "rb2501" not in runtime._last_prices  # noqa: SLF001
        # 旧合约反查保留：_symbol_of 与 trades 审计仍需要
        assert runtime._contract_symbols["rb2501"] == "rb"  # noqa: SLF001
        assert runtime._symbol_of("rb2501") == "rb"
        assert runtime._symbol_of("rb2505") == "rb"
        # 旧合约不再有活仓
        assert all(
            position.contract != "rb2501" for position in runtime.instance.open_positions()
        )

    def test_roll_position_normalizes_uppercase_contract_keys(self) -> None:
        runtime = _runtime()
        _open(runtime, "rb", "RB2501", "3280")
        _hold_verdict(runtime, "rb")
        runtime._last_prices["rb"] = Price(Decimal("3280"))  # noqa: SLF001
        runtime._last_prices["rb2501"] = Price(Decimal("3280"))  # noqa: SLF001

        assert runtime.roll_position(
            _roll_event("rb", "RB2501", "RB2505", "3270", "3330")
        ).handled == 1

        # 键统一小写：不得出现 RB2505/rb2505 双键
        assert "RB2505" not in runtime._last_prices  # noqa: SLF001
        assert runtime._last_prices["rb2505"] == Price(Decimal("3330"))  # noqa: SLF001
        assert "rb2501" not in runtime._last_prices  # noqa: SLF001
        assert runtime._symbol_of("RB2505") == "rb"

    def test_czce_lowercase_contract_reverse_lookup_returns_upper_symbol(self) -> None:
        runtime = _runtime("TA", exchange="CZCE")
        _open(runtime, "TA", "ta2610", "5000", quantity="5")
        _hold_verdict(runtime, "TA")
        assert runtime._symbol_of("ta2610") == "TA"

        assert runtime.roll_position(
            _roll_event("TA", "ta2610", "ta2701", "5000", "5050")
        ).handled == 1

        # 剥数字兜底会得到 "ta"≠"TA"：必须靠 _contract_symbols 命中
        assert runtime._symbol_of("ta2701") == "TA"
        assert runtime._contract_symbols["ta2701"] == "TA"  # noqa: SLF001
        assert runtime._last_prices["ta2701"] == Price(Decimal("5050"))  # noqa: SLF001
        # Instrument 要求 contract 原样以 symbol 开头（CZCE 品种大写/合约小写），
        # 只对齐大小写、不改月份。
        assert runtime.instruments["TA"].contract.lower() == "ta2701"

    def test_roll_equity_matches_symbol_valuation_without_jump(self) -> None:
        runtime = _runtime()
        _open(runtime, "rb", "rb2501", "3270")
        _hold_verdict(runtime, "rb")
        runtime._last_prices["rb"] = Price(Decimal("3270"))  # noqa: SLF001
        runtime._last_prices["rb2501"] = Price(Decimal("3270"))  # noqa: SLF001
        before = Decimal(runtime.equity)

        runtime.roll_position(_roll_event("rb", "rb2501", "rb2505", "3270", "3330"))
        after = Decimal(runtime.equity)
        assert runtime.broker is not None

        # 换月后新仓成本=新价，浮动盈亏必须为 0：不能出现 |new-old|×qty×mult 跳变
        assert after == Decimal(runtime.broker.balance)
        symbol_valued = Decimal(runtime.broker.equity({"rb": Price(Decimal("3330"))}))
        assert after == symbol_valued
        assert before - after < Decimal("500")  # 只差两腿费用

    def test_roll_position_fail_closed_on_invalid_new_contract(self) -> None:
        runtime = _runtime()
        _open(runtime, "rb", "rb2501", "3280")

        try:
            runtime.roll_position(_roll_event("rb", "rb2501", "KQ.m@SHFE.rb", "3270", "3330"))
        except Exception as exc:  # noqa: BLE001 - 断言异常类型在下面
            assert type(exc).__name__ == "StrategyRuntimeError"
        else:  # pragma: no cover - 不抛即失败
            raise AssertionError("非法换月合约必须 fail-closed")

        # 未成交、未半更新
        assert runtime.instruments["rb"].contract == "rb9999"
        assert [p.contract for p in runtime.instance.open_positions()] == ["rb2501"]


class TestCzceRollEndToEnd:
    """CZCE（品种大写 TA / 合约小写 ta）CODE 回测换月真实事件端到端。

    INV-B4-2 口径：只校验「换月引入的键」——新合约键必须存在、旧合约键必须
    删除；symbol 键（"TA"）不是换月引入的，不在该不变量内。
    ``broker.equity`` 先按 ``position.contract`` 查活价，再回退 ``symbol`` 键；
    CODE bar 合约已归一为小写身份键，所以命中合约键，不依赖大写合约的
    symbol 回退（该回退保留给恢复/适配层以 symbol 建索引的场景）。
    """

    def _run(self) -> tuple[StrategyRuntime, object, object]:
        runtime = StrategyRuntime(
            instance_id="si-ta-roll",
            strategy_code=TA_CODE,
            params={},
            subscriptions=[{"symbol": "TA", "interval": "15m"}],
            mode="BACKTEST",
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
            state={},
            cost_model=legacy_cost_model(symbol="TA", exchange="CZCE"),
        )

        def bar(minutes: int, ts: datetime, price: str, contract: str) -> Bar:
            value = Decimal(price)
            return Bar(
                symbol="TA",
                interval_minutes=minutes,
                ts=ts,
                open=value,
                high=value + Decimal("2"),
                low=value - Decimal("2"),
                close=value,
                volume=Decimal("100"),
                contract=contract,
            )

        # 真实事件 ts=09:00（2024-12-16）。执行 1m 从 08:50 起，ta501 最后一根
        # ts=08:58（收盘 08:59）在 09:00 换月前处理完；ta505 从 ts=08:59 起。
        # 这样换月后不会再有旧合约 bar 把 ta501 活价写回（引擎在 ts 组前执行换月）。
        signal_bars = {
            ("TA", 15): [
                bar(15, TA_TS - timedelta(minutes=30), TA_OLD_PRICE, TA_OLD),
                bar(15, TA_TS - timedelta(minutes=15), TA_NEW_PRICE, TA_NEW),
            ]
        }
        execution_bars = {
            "TA": [
                bar(
                    1,
                    TA_TS - timedelta(minutes=10) + timedelta(minutes=index),
                    TA_OLD_PRICE if index < 9 else TA_NEW_PRICE,
                    TA_OLD if index < 9 else TA_NEW,
                )
                for index in range(20)
            ]
        }
        event = RollEvent(
            symbol="TA",
            ts=TA_TS,
            old_contract="TA501",
            new_contract="TA505",
            old_price=Decimal(TA_OLD_PRICE),
            new_price=Decimal(TA_NEW_PRICE),
            source="l7_l8",
            verified=True,
            validation="ok",
        )
        engine = MultiPeriodBacktestEngine(
            runtime,
            signal_bars,
            execution_bars,
            roll_book=RollBook({"TA": [event]}),
            roll_adjust="none",
        )
        result = engine.run()
        report = build_strategy_report(
            run_id="ta-roll",
            config=MultiPeriodBacktestConfig(
                strategy_name="ta-demo",
                code_hash="ta",
                params={},
                signal_intervals=("15m",),
                execution_interval="1m",
                subscriptions=(("TA", "15m"),),
                roll_events=(
                    {
                        "symbol": "TA",
                        "ts": event.ts.isoformat(),
                        "old_contract": "TA501",
                        "new_contract": "TA505",
                        "old_price": TA_OLD_PRICE,
                        "new_price": TA_NEW_PRICE,
                    },
                ),
            ),
            result=result,
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
        )
        return runtime, result, report

    def test_czce_roll_executes_and_contract_state_is_consistent(
        self, _trading_calendar_cache: Path
    ) -> None:
        # 真实事件 ts=2024-12-16；conftest 测试日历默认只覆盖 2025-2027，
        # 这里仅为该用例补 2024（与全历史 1m 用例同口径），不改产品日历。
        from futures_trading.common import trading_calendar

        payload = json.loads(_trading_calendar_cache.read_text(encoding="utf-8"))
        payload["holidays"] = sorted(
            {*payload.get("holidays", []), "2024-01-01", "2024-05-01"}
            | {f"2024-02-{day:02d}" for day in range(12, 17)}
            | {f"2024-10-{day:02d}" for day in range(1, 8)}
        )
        _trading_calendar_cache.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        trading_calendar.reset_cache()

        runtime, result, report = self._run()
        # ① 换月确实执行（不是“事件存在但空仓跳过”）
        assert len(result.roll_events) == 1
        executed = result.roll_events[0]
        assert executed["status"] == "EXECUTED"
        assert executed["qty"] >= 1
        assert report.config["roll_executed_count"] == 1
        # 报告逐事件带运行期 status（输入事件行不再只有静态字段）。
        assert [row["status"] for row in report.config["roll_events"]] == ["EXECUTED"]
        assert report.config["roll_events"][0]["qty"] == executed["qty"]

        # ② 对外元数据 = registry 形式（CZCE 大写），不随 bar 小写抖动
        assert runtime.instruments["TA"].contract == "TA505"

        # ③ 换月引入的活价键：新键存在、旧键删除、无大小写双键
        assert runtime._last_prices["ta505"] == Price(Decimal(TA_NEW_PRICE))  # noqa: SLF001
        assert "ta501" not in runtime._last_prices  # noqa: SLF001
        assert "TA505" not in runtime._last_prices  # noqa: SLF001
        assert runtime._contract_symbols["ta505"] == "TA"  # noqa: SLF001

        # ④ 成交合约：平旧 ta501、开新 ta505，且新仓可用 position("TA") 命中
        closes = [t for t in result.trades if t["offset"] == "CLOSE"]
        opens = [t for t in result.trades if t["offset"] == "OPEN"]
        roll_close = [t for t in closes if t["contract"] == TA_OLD]
        roll_open = [t for t in opens if t["contract"] == TA_NEW]
        assert len(roll_close) == 1
        assert len(roll_open) == 1
        assert roll_open[0]["symbol"] == "TA"
        # roll_events[].qty 是**手数**（与内置引擎同口径），不是仓位桶数；
        # 旧实现写 handled（恒 1），83 手的持仓会被报告成 1 手。
        closed_lots = Decimal(str(roll_close[0]["quantity"]))
        assert closed_lots > Decimal("1")
        assert Decimal(str(executed["qty"])) == closed_lots
        position = runtime.position("TA")
        assert position is not None
        assert position.contract == TA_NEW

        # ⑤ 换月根无单根跳变：权益差 = 两腿手续费（10 元/手 × 两手腿），
        #    不含 |new-old|×multiplier×qty（TA 乘数 5，价差 98 会放大 490/手）。
        qty = Decimal(str(roll_close[0]["quantity"]))
        curve = {ts: Decimal(equity) for ts, equity in result.equity_curve}
        before = curve[TA_TS - timedelta(minutes=1)]
        after = curve[TA_TS]
        assert after - before == Decimal("-20") * qty

    def test_czce_roll_event_matches_lowercase_position(self) -> None:
        runtime = _runtime("TA", exchange="CZCE")
        _open(runtime, "TA", "ta2610", "5000", quantity="5")
        _hold_verdict(runtime, "TA")
        # roll_position 的匹配必须归一：事件大写 TA2610 命中持仓小写 ta2610。
        assert runtime.roll_position(
            _roll_event("TA", "TA2610", "TA2701", "5000", "5050")
        ).handled == 1
        assert runtime.instruments["TA"].contract.lower() == "ta2701"
        position = runtime.position("TA")
        assert position is not None
        assert position.contract == "ta2701"


class TestOldPriceConditionalRemoval:
    def test_old_price_retained_when_old_contract_still_open(self) -> None:
        runtime = _runtime()
        _open(runtime, "rb", "rb2501", "3280", quantity="4")
        _open(runtime, "rb", "rb2505", "3330", quantity="6")
        runtime._last_prices["rb2501"] = Price(Decimal("3280"))  # noqa: SLF001

        runtime._apply_roll_state(  # noqa: SLF001 - 直接验证纯状态迁移
            "rb", "rb2501", "rb2505", Price(Decimal("3330")), TS
        )

        assert runtime._last_prices["rb2501"] == Price(Decimal("3280"))  # noqa: SLF001
        assert runtime._last_prices["rb2505"] == Price(Decimal("3330"))  # noqa: SLF001
        assert any(
            level == "WARNING" and "rb2501" in message
            for level, message, _ in runtime.logs
        )
        retained = [
            item
            for item in runtime.observations
            if item["rule"] == RISK_ROLL_OLD_PRICE_RETAINED
        ]
        assert retained and retained[0]["severity"] == RiskSeverity.HIGH
        assert retained[0]["detail"]["old_contract"] == "rb2501"

    def test_old_price_removed_when_no_position_on_old_contract(self) -> None:
        runtime = _runtime()
        # 放一条**已平光**（quantity=0）的旧合约记录：open_positions() 不返回它，
        # 用于区分「无持仓」与「无记录」——两者都删旧价，但只有前者是真实分支；
        # 空 instance 也能通过旧断言，判别力不足。
        runtime.instance.positions["rb2501"] = Position(
            instance_id=runtime.instance_id,
            contract="rb2501",
            direction=Direction.LONG,
            multiplier=Decimal("10"),
        )
        runtime._last_prices["rb2501"] = Price(Decimal("3280"))  # noqa: SLF001

        runtime._apply_roll_state(  # noqa: SLF001
            "rb", "rb2501", "rb2505", Price(Decimal("3330")), TS
        )

        assert not runtime._has_open_contract("rb2501")  # noqa: SLF001
        assert "rb2501" not in runtime._last_prices  # noqa: SLF001
        assert runtime._last_prices["rb2505"] == Price(Decimal("3330"))  # noqa: SLF001
        # 必须是「删价」分支：不得残留 ROLL_OLD_PRICE_RETAINED 观测。
        assert [
            item
            for item in runtime.observations
            if item["rule"] == RISK_ROLL_OLD_PRICE_RETAINED
        ] == []


class TestNormalizeContractSelfHeal:
    def test_month_contract_bar_writes_back_instrument(self) -> None:
        runtime = _runtime()
        assert runtime.instruments["rb"].contract == "rb9999"
        bar = Bar(
            symbol="rb",
            interval_minutes=15,
            ts=TS,
            open=Price(Decimal("3300")),
            high=Price(Decimal("3310")),
            low=Price(Decimal("3290")),
            close=Price(Decimal("3300")),
            volume=Quantity(Decimal("100")),
            contract="RB2505",  # 大写输入：必须归一为身份键才可进持仓/订单
        )

        normalized = runtime._normalize_contract(bar)  # noqa: SLF001

        # 归一不只回写品种状态，bar 自身也必须变成内部身份键（小写）。
        assert normalized.contract == "rb2505"
        assert normalized is not bar
        assert runtime.instruments["rb"].contract == "rb2505"
        assert runtime.pipeline._instruments["rb"] is runtime.instruments["rb"]  # noqa: SLF001

    def test_continuous_label_never_writes_back_instrument(self) -> None:
        runtime = _runtime()
        bar = Bar(
            symbol="rb",
            interval_minutes=15,
            ts=TS,
            open=Price(Decimal("3300")),
            high=Price(Decimal("3310")),
            low=Price(Decimal("3290")),
            close=Price(Decimal("3300")),
            volume=Quantity(Decimal("100")),
            contract="rb9999",
        )

        runtime._normalize_contract(bar)  # noqa: SLF001

        assert runtime.instruments["rb"].contract == "rb9999"


class TestOtherRuntimesKeepNoContractPriceCache:
    """回归锁：换月/运行期后不得残留旧合约键，活价缓存只按 symbol 索引。

    用**运行期断言**（不做源码 grep）：只锁可观察行为，实现重命名/重构不会
    误报，而真正回归（按合约建缓存、旧键残留）一定会失败。
    """

    def test_roll_leaves_no_stale_old_contract_key_and_registry_form(self) -> None:
        runtime = _runtime("TA", exchange="CZCE")
        _open(runtime, "TA", "ta501", "4812", quantity="2")
        _hold_verdict(runtime, "TA")
        runtime._last_prices["TA"] = Price(Decimal("4812"))  # noqa: SLF001
        runtime._last_prices["ta501"] = Price(Decimal("4812"))  # noqa: SLF001

        assert (
            runtime.roll_position(
                _roll_event("TA", "TA501", "TA505", "4812", "4910")
            ).handled
            == 1
        )

        # 旧合约键（含大写形态）都不得残留；新键只有一个身份键形态。
        assert "ta501" not in runtime._last_prices  # noqa: SLF001
        assert "TA501" not in runtime._last_prices  # noqa: SLF001
        assert runtime._last_prices["ta505"] == Price(Decimal("4910"))  # noqa: SLF001
        # 对外真相仍是 registry 形态（品种大写）：行情合约小写不得外溢。
        assert runtime.instruments["TA"].contract == "TA505"
        assert runtime._contract_symbols["ta505"] == "TA"  # noqa: SLF001

    def test_ir_runtime_last_prices_indexed_by_symbol_only(self) -> None:
        ir_runtime = _ir_runtime()
        bar = Bar(
            symbol="rb",
            interval_minutes=1,
            ts=TS,
            open=Price(Decimal("3300")),
            high=Price(Decimal("3310")),
            low=Price(Decimal("3290")),
            close=Price(Decimal("3300")),
            volume=Quantity(Decimal("100")),
            contract="rb2505",
        )

        ir_runtime.on_execution_bar(bar)

        # IR/live 的活价缓存只按 symbol：出现合约键就会在换月后留下旧价。
        assert set(ir_runtime._last_prices) == {"rb"}  # noqa: SLF001
        assert ir_runtime._last_prices["rb"] == Decimal("3300")  # noqa: SLF001


class TestRollVerdictCloseOnlyB6:
    """B-6：roll_position 的裁决分支（缺失/超时/反向 fail-closed 只平旧）。"""

    def test_verdict_missing_fails_closed_close_only(self) -> None:
        """裁决缺失（恢复持仓无信号 bar 结论）→ CLOSE_ONLY + P1，不留旧仓。"""
        runtime = _runtime()
        _open(runtime, "rb", "rb2501", "3280")
        runtime._last_prices["rb"] = Price(Decimal("3280"))  # noqa: SLF001
        runtime._last_prices["rb2501"] = Price(Decimal("3280"))  # noqa: SLF001

        result = runtime.roll_position(
            _roll_event("rb", "rb2501", "rb2505", "3270", "3330")
        )

        assert result.handled == 1
        assert result.close_only is True
        assert result.reason == "VERDICT_MISSING"
        assert result.verdict_action is None
        # 旧合约平掉、不留残留；无开新腿成交
        assert runtime.instance.open_positions() == []
        assert runtime.broker is not None
        assert not any(
            trade["contract"] == "rb2505" for trade in runtime.broker.trade_log
        )
        # B-4 五项状态仍完整刷新到新主力（instruments 归属更新，供后续信号 bar 解析）
        assert runtime.instruments["rb"].contract == "rb2505"
        assert runtime.pipeline._instruments["rb"] is runtime.instruments["rb"]  # noqa: SLF001
        assert runtime._contract_symbols["rb2505"] == "rb"  # noqa: SLF001
        assert runtime._last_prices["rb2505"] == Price(Decimal("3330"))  # noqa: SLF001
        assert "rb2501" not in runtime._last_prices  # noqa: SLF001
        rules = [str(obs["rule"]) for obs in runtime.observations]
        assert "ROLL_CLOSE_ONLY" in rules
        missing = next(
            obs
            for obs in runtime.observations
            if obs["rule"] == "RISK_ROLL_VERDICT_MISSING"
        )
        assert missing["severity"] == RiskSeverity.HIGH

    def test_verdict_stale_beyond_three_signal_bars_is_missing(self) -> None:
        """构造 4 个信号 bar 周期前的陈旧裁决 → 视同缺失走 CLOSE_ONLY。"""
        runtime = _runtime()
        _open(runtime, "rb", "rb2501", "3280")
        runtime._verdict_seq["rb"] = 4  # noqa: SLF001
        runtime._last_verdict["rb"] = RollVerdict(  # noqa: SLF001
            "HOLD", Direction.LONG, TS, 0
        )

        result = runtime.roll_position(
            _roll_event("rb", "rb2501", "rb2505", "3270", "3330")
        )

        assert result.close_only is True
        assert result.reason == "VERDICT_STALE"
        assert result.verdict_action == "HOLD"
        assert runtime.instance.open_positions() == []
        rules = [str(obs["rule"]) for obs in runtime.observations]
        assert "RISK_ROLL_VERDICT_MISSING" in rules

    def test_verdict_within_three_signal_bars_is_fresh(self) -> None:
        """lag = 3（≤ 阈值）仍算新鲜：同向持有 → 正常双腿换月。"""
        runtime = _runtime()
        _open(runtime, "rb", "rb2501", "3280")
        runtime._verdict_seq["rb"] = 3  # noqa: SLF001
        runtime._last_verdict["rb"] = RollVerdict(  # noqa: SLF001
            "HOLD", Direction.LONG, TS, 0
        )

        result = runtime.roll_position(
            _roll_event("rb", "rb2501", "rb2505", "3270", "3330")
        )

        assert result.handled == 1
        assert result.close_only is False
        assert [p.contract for p in runtime.instance.open_positions()] == ["rb2505"]

    def test_verdict_opposite_direction_closes_only(self) -> None:
        """裁决=反向持有（策略要做空）→ 只平旧，不开新腿。"""
        runtime = _runtime()
        _open(runtime, "rb", "rb2501", "3280")
        runtime._last_verdict["rb"] = RollVerdict(  # noqa: SLF001
            "HOLD", Direction.SHORT, TS, runtime._verdict_seq.get("rb", 0)  # noqa: SLF001
        )

        result = runtime.roll_position(
            _roll_event("rb", "rb2501", "rb2505", "3270", "3330")
        )

        assert result.handled == 1
        assert result.close_only is True
        assert result.reason == "SIGNAL_EXIT"
        assert result.verdict_direction == "SHORT"
        assert runtime.instance.open_positions() == []
        assert runtime.broker is not None
        assert not any(
            trade["contract"] == "rb2505" for trade in runtime.broker.trade_log
        )
        # 反向不是缺失：不写 P1
        assert "RISK_ROLL_VERDICT_MISSING" not in [
            str(obs["rule"]) for obs in runtime.observations
        ]
