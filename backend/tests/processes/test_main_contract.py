"""主力合约解析 + 换约移仓的单测（配置路径隔离到 tmp，避免污染其他测试）。"""

from __future__ import annotations

import time
from datetime import datetime
from decimal import Decimal

import pytest

from futures_trading.common.instrument_registry import known_symbols
from futures_trading.trading.application import main_contract_service as mcs


class _NoQuoteReader:
    """测试默认禁用 Redis：视为“该品种没有 TQ 快照”。"""

    def read_tq_contract_sync(self, _symbol: str) -> str | None:
        return None


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch) -> None:
    """每个用例用独立配置文件 + 清空进程缓存（动态快照读取默认禁用）。"""
    monkeypatch.setattr(mcs, "CONFIG_PATH", tmp_path / "main_contracts.json")
    mcs._cache.clear()
    mcs._loaded = False
    mcs._live_cache.clear()
    mcs._live_error_until = 0.0
    mcs._live_reader = _NoQuoteReader()  # type: ignore[assignment]


class TestMainContractResolve:
    def test_placeholder_when_no_config(self) -> None:
        """未配置时回退占位合约（保持与 Instrument 的契约兼容）。"""
        assert mcs.resolve("zzzz") == "zzzz9999"

    def test_update_then_resolve(self) -> None:
        mcs.update("rb", "rb2701")
        assert mcs.resolve("rb") == "rb2701"

    def test_update_rejects_mismatched_symbol(self) -> None:
        import pytest

        with pytest.raises(ValueError, match="必须以 symbol"):
            mcs.update("rb", "hc2701")


class _FakeReader:
    """固定返回（或抛异常）的 TQ 快照合约读取器。"""

    def __init__(self, contract: str | None = None, error: Exception | None = None) -> None:
        self.contract = contract
        self.error = error
        self.calls: list[str] = []

    def read_tq_contract_sync(self, symbol: str) -> str | None:
        self.calls.append(symbol)
        if self.error is not None:
            raise self.error
        return self.contract


class TestDynamicResolve:
    """2026-11-16 夜盘验收修复：无映射品种不再兜底 9999（CONTRACT_MISMATCH 根因）。"""

    def test_tq_snapshot_contract_beats_stale_config(self, monkeypatch) -> None:
        """TQ 快照是真实主力：覆盖本地陈旧配置（CF 配置为 5 月合约仍解析 1 月）。"""
        mcs.update("CF", "CF605")
        monkeypatch.setattr(mcs, "_live_reader", _FakeReader("CZCE.CF701"))  # type: ignore[arg-type]
        assert mcs.resolve("CF") == "CF701"

    def test_snapshot_contract_strips_exchange_prefix(self, monkeypatch) -> None:
        monkeypatch.setattr(mcs, "_live_reader", _FakeReader("CZCE.CJ701"))  # type: ignore[arg-type]
        assert mcs.resolve("CJ") == "CJ701"

    def test_foreign_or_invalid_snapshot_contract_is_rejected(self, monkeypatch) -> None:
        """快照合约不属于该品种（污染/串键）→ 忽略，回退规则合约而非占位。"""
        monkeypatch.setattr(mcs, "_live_reader", _FakeReader("hc2701"))  # type: ignore[arg-type]
        resolved = mcs.resolve("rb")
        assert resolved != "rb9999"
        assert mcs._belongs_to("rb", resolved)
        assert mcs._live_cache["rb"][1] == ""  # 负缓存，避免每请求重读

    @pytest.mark.parametrize("bad", ["CF9999", "CF60101", "CF", "CF6x1"])
    def test_illegal_contract_codes_are_not_believed(self, bad: str) -> None:
        assert mcs._belongs_to("CF", bad) is False

    def test_unmapped_symbol_uses_exchange_rule_not_placeholder(self) -> None:
        """无配置、无快照的品种（CF/CJ/AP/jd/lh 等）用交易所月份规则兜底。"""
        for symbol in ("CF", "CJ", "AP", "jd", "lh"):
            resolved = mcs.resolve(symbol)
            assert resolved != f"{symbol}9999"
            assert mcs._belongs_to(symbol, resolved)

    def test_exchange_rule_covers_all_registered_symbols(self) -> None:
        """规则必须覆盖全部 86 个注册品种（不得只写死 5 个）。"""
        symbols = known_symbols()
        assert len(symbols) >= 86
        for symbol in symbols:
            contract = mcs.rule_contract(symbol)
            assert contract, f"{symbol} 无主力月份规则"
            assert mcs._belongs_to(symbol, contract), (symbol, contract)

    def test_snapshot_contract_cache_ttl_and_refresh(self, monkeypatch) -> None:
        """TTL 内不重复读 Redis；过期后重新读取（换月 30s 内生效）。"""
        reader = _FakeReader("CZCE.CF701")
        monkeypatch.setattr(mcs, "_live_reader", reader)  # type: ignore[arg-type]
        assert mcs.resolve("CF") == "CF701"
        assert mcs.resolve("CF") == "CF701"
        assert reader.calls == ["CF"]

        # 模拟缓存过期且 TQ 已换月
        reader.contract = "CZCE.CF705"
        ts, _value = mcs._live_cache["CF"]
        mcs._live_cache["CF"] = (ts - mcs._LIVE_CACHE_TTL_SECONDS - 1, _value)
        assert mcs.resolve("CF") == "CF705"
        assert reader.calls == ["CF", "CF"]

    def test_redis_failure_cools_down_and_falls_back(self, monkeypatch) -> None:
        """Redis 不可用：回退配置/规则，并进入冷却期（避免每次请求阻塞）。"""
        reader = _FakeReader(error=RuntimeError("redis down"))
        monkeypatch.setattr(mcs, "_live_reader", reader)  # type: ignore[arg-type]

        resolved = mcs.resolve("CF")
        assert resolved != "CF9999"
        assert mcs._live_error_until > time.monotonic()
        # 冷却期内不再调用 reader
        assert mcs.resolve("CF") == resolved
        assert reader.calls == ["CF"]


class _RollFakeBroker:
    """记录换月命令并返回带 order_id 的 Order（新 `_rollover` 依赖它）。"""

    def __init__(self) -> None:
        self.cmds: list = []

    def submit(self, command):  # noqa: ANN001, ANN202
        from futures_trading.trading.domain.model.order import Order

        self.cmds.append(command)
        return Order(
            order_id=f"fake-{len(self.cmds)}",
            idempotency_key=command.idempotency_key,
            instance_id=command.instance_id,
            contract=command.contract,
            symbol=command.symbol,
            direction=command.direction,
            offset=command.offset,
            quantity=command.quantity,
            price_type=command.price_type,
        )


class _RollFakePos:
    """持有真实 Quantity 的持仓快照（`RollInput` 需要今昨桶与均价）。"""

    def __init__(self, quantity: str, contract: str = "rb2610") -> None:
        from futures_trading.common.types import Quantity
        from futures_trading.trading.domain.model.signal import Direction

        self.contract = contract
        self.direction = Direction.LONG
        self.quantity = Quantity(Decimal(quantity))
        self.today_quantity = Quantity(Decimal(quantity))
        self.yesterday_quantity = Quantity(Decimal("0"))
        self.avg_price = Decimal("3000")


def _roll_engine(position: _RollFakePos) -> tuple[object, _RollFakeBroker]:
    """最小引擎替身：只装配 `_rollover` 新契约需要的属性。"""
    from types import SimpleNamespace

    from futures_trading.common.instrument_registry import get_instrument
    from futures_trading.trading.domain.roll_policy import RollPolicy
    from futures_trading.trading.infrastructure.backtest.engine import BacktestEngine

    engine = BacktestEngine.__new__(BacktestEngine)  # 不触发 __init__
    engine.roll_policy = RollPolicy()
    engine.config = SimpleNamespace(position_cap_per_symbol=None)
    engine.instruments = {"rb": get_instrument("rb")}
    engine._roll_blocked = set()
    engine._roll_events = []
    engine._pending_rolls = []
    engine.instance = type(
        "I",
        (),
        {
            "instance_id": "bt-1",
            "open_positions": lambda _self: [position],
        },
    )()
    broker = _RollFakeBroker()
    engine.broker = broker
    return engine, broker


class TestRollover:
    def test_rollover_closes_old_and_opens_new(self) -> None:
        """持仓合约与 bar 的来源合约不同 → 平旧开新两笔市价单。"""
        from futures_trading.trading.application.dtos import Bar

        engine, broker = _roll_engine(_RollFakePos("3"))

        bar = Bar(
            symbol="rb",
            interval_minutes=5,
            ts=datetime(2026, 9, 14, 11, 5),
            open=Decimal("3050"),
            high=Decimal("3055"),
            low=Decimal("3045"),
            close=Decimal("3052"),
            volume=Decimal("100"),
            contract="rb2701",  # 换约后的新主力
        )
        engine._rollover({"rb": bar})  # type: ignore[attr-defined]

        assert len(broker.cmds) == 2
        close_cmd, open_cmd = broker.cmds
        assert close_cmd.contract == "rb2610"
        assert str(close_cmd.direction) in ("SHORT", "Direction.SHORT")
        assert open_cmd.contract == "rb2701"
        assert str(open_cmd.direction) in ("LONG", "Direction.LONG")

    def test_rollover_accepts_uppercase_source_contract(self) -> None:
        """F-105：历史大写 contract（TDX RB2701）仍须进入换月分支。"""
        from futures_trading.trading.application.dtos import Bar

        engine, broker = _roll_engine(_RollFakePos("2"))

        bar = Bar(
            symbol="rb",
            interval_minutes=5,
            ts=datetime(2026, 9, 14, 11, 5),
            open=Decimal("3050"),
            high=Decimal("3055"),
            low=Decimal("3045"),
            close=Decimal("3052"),
            volume=Decimal("100"),
            contract="RB2701",  # 历史大写来源合约
        )
        engine._rollover({"rb": bar})  # type: ignore[attr-defined]

        assert len(broker.cmds) == 2
        assert broker.cmds[0].contract == "rb2610"
        assert broker.cmds[1].contract == "RB2701"

    def test_no_rollover_when_contract_unchanged(self) -> None:
        from futures_trading.trading.application.dtos import Bar
        from futures_trading.trading.infrastructure.backtest.engine import BacktestEngine

        class _FakeBroker:
            def __init__(self) -> None:
                self.cmds: list = []

            def submit(self, command):  # noqa: ANN001
                self.cmds.append(command)
                return None

        class _FakePos:
            contract = "rb2701"

        engine = BacktestEngine.__new__(BacktestEngine)
        engine.instance = type("I", (), {"instance_id": "bt-1", "open_positions": lambda _self: [_FakePos()]})()
        broker = _FakeBroker()
        engine.broker = broker

        bar = Bar(
            symbol="rb",
            interval_minutes=5,
            ts=datetime(2026, 10, 22, 15, 0),
            open=Decimal("3055"),
            high=Decimal("3060"),
            low=Decimal("3050"),
            close=Decimal("3059"),
            volume=Decimal("100"),
            contract="rb2701",
        )
        engine._rollover({"rb": bar})
        assert broker.cmds == []
