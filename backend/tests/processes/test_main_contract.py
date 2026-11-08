"""主力合约解析 + 换约移仓的单测（配置路径隔离到 tmp，避免污染其他测试）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from futures_trading.trading.application import main_contract_service as mcs


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch) -> None:
    """每个用例用独立配置文件 + 清空进程缓存。"""
    monkeypatch.setattr(mcs, "CONFIG_PATH", tmp_path / "main_contracts.json")
    mcs._cache.clear()
    mcs._loaded = False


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


class TestRollover:
    def test_rollover_closes_old_and_opens_new(self) -> None:
        """持仓合约与 bar 的来源合约不同 → 平旧开新两笔市价单。"""
        from futures_trading.trading.application.dtos import Bar
        from futures_trading.trading.domain.model.signal import Direction

        class _FakeBroker:
            def __init__(self) -> None:
                self.cmds: list = []

            def submit(self, command):  # noqa: ANN001
                self.cmds.append(command)
                return None

        class _FakePos:
            contract = "rb2610"
            direction = Direction.LONG

            class quantity:
                @staticmethod
                def __int__() -> int:
                    return 3

        from futures_trading.trading.infrastructure.backtest.engine import BacktestEngine

        engine = BacktestEngine.__new__(BacktestEngine)  # 不触发 __init__（只需 _rollover）
        engine.instance = type(
            "I", (), {"instance_id": "bt-1", "open_positions": lambda _self: [_FakePos()]}
        )()
        broker = _FakeBroker()
        engine.broker = broker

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
        engine._rollover({"rb": bar})

        assert len(broker.cmds) == 2
        close_cmd, open_cmd = broker.cmds
        assert close_cmd.contract == "rb2610"
        assert str(close_cmd.direction) in ("SHORT", "Direction.SHORT")
        assert open_cmd.contract == "rb2701"
        assert str(open_cmd.direction) in ("LONG", "Direction.LONG")

    def test_rollover_accepts_uppercase_source_contract(self) -> None:
        """F-105：历史大写 contract（TDX RB2701）仍须进入换月分支。"""
        from futures_trading.trading.application.dtos import Bar
        from futures_trading.trading.domain.model.signal import Direction

        class _FakeBroker:
            def __init__(self) -> None:
                self.cmds: list = []

            def submit(self, command):  # noqa: ANN001
                self.cmds.append(command)
                return None

        class _FakePos:
            contract = "rb2610"
            direction = Direction.LONG

            class quantity:
                @staticmethod
                def __int__() -> int:
                    return 2

        from futures_trading.trading.infrastructure.backtest.engine import BacktestEngine

        engine = BacktestEngine.__new__(BacktestEngine)
        engine.instance = type(
            "I", (), {"instance_id": "bt-1", "open_positions": lambda _self: [_FakePos()]}
        )()
        broker = _FakeBroker()
        engine.broker = broker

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
        engine._rollover({"rb": bar})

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
