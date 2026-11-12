"""回测任务服务：请求快照、权益文件、行情 NaN 归一化。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.trading.application.backtest_service import BacktestJobSpec
from futures_trading.trading.infrastructure.backtest import backtest_store
from futures_trading.trading.infrastructure.parquet_store import df_to_bars

START = datetime(2026, 1, 5, tzinfo=UTC)


class TestJobSpec:
    def test_symbols_dedup_and_decimals(self) -> None:
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb", "rb", "hc"],
                "interval": "15m",
                "params": {"fast_window": 5},
                "risk_per_trade_pct": "0.02",
                "stop_multiplier": "3",
                "initial_capital": "500000",
            }
        )
        assert spec.symbols == ("rb", "hc")
        assert spec.risk_per_trade_pct == Decimal("0.02")
        assert spec.stop_multiplier == Decimal("3")
        assert spec.interval_minutes() == 15
        assert spec.to_dict()["symbols"] == ["rb", "hc"]

    def test_interval_minutes(self) -> None:
        assert BacktestJobSpec.from_dict({"symbols": ["rb"], "interval": "day"}).interval_minutes() == 1440
        assert BacktestJobSpec.from_dict({"symbols": ["rb"], "interval": "4h"}).interval_minutes() == 240
        assert BacktestJobSpec.from_dict({"symbols": ["rb"], "interval": "1m"}).interval_minutes() == 1

    def test_nullable_strategy_fields_use_defaults(self) -> None:
        spec = BacktestJobSpec.from_dict(
            {
                "symbols": ["rb"],
                "interval": "day",
                "strategy_id": None,
                "strategy_version": None,
                "signal_intervals": None,
                "execution_interval": None,
            }
        )
        assert spec.strategy_id is None
        assert spec.strategy_version == 1
        assert spec.signal_intervals == ()
        assert spec.execution_interval == "1m"

    def test_empty_symbols_rejected(self) -> None:
        with pytest.raises(ValidationError, match="不能为空"):
            BacktestJobSpec.from_dict({"symbols": []})

    def test_missing_data_rejected(self) -> None:
        spec = BacktestJobSpec.from_dict({"symbols": ["NOT_A_SYMBOL"], "interval": "day"})
        with pytest.raises(ValidationError, match="无 day 历史数据"):
            spec.validate()


class TestEquityStore:
    def test_roundtrip(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backtest_store, "BACKTEST_ROOT", tmp_path)
        points = [
            (START + timedelta(days=i), Decimal(str(1000 + i)))
            for i in range(3)
        ]
        path = backtest_store.save_equity_curve("bt-test", points)
        assert path is not None and path.exists()
        loaded = backtest_store.load_equity_curve("bt-test", max_points=100)
        assert len(loaded) == 3
        assert loaded[0]["equity"] == "1000"
        assert loaded[-1]["equity"] == "1002"

    def test_downsample_keeps_last(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backtest_store, "BACKTEST_ROOT", tmp_path)
        points = [(START + timedelta(minutes=i), Decimal(str(i))) for i in range(100)]
        backtest_store.save_equity_curve("bt-test", points)
        loaded = backtest_store.load_equity_curve("bt-test", max_points=10)
        assert len(loaded) == 10
        assert loaded[-1]["equity"] == "99"


class TestDfToBars:
    def test_nan_metadata_overridden(self) -> None:
        frame = pd.DataFrame(
            [
                {
                    "symbol": None,
                    "interval_minutes": None,
                    "ts": START,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.5,
                    "volume": 10.0,
                    "open_interest": float("nan"),
                    "contract": None,
                }
            ]
        )
        bars = df_to_bars(frame, symbol="rb", interval_minutes=5)
        assert len(bars) == 1
        assert bars[0].symbol == "rb"
        assert bars[0].interval_minutes == 5
        assert bars[0].contract == ""
        assert bars[0].open_interest == 0


class TestContractMap:
    def test_contract_for_and_roll_days(self) -> None:
        from datetime import date

        from futures_trading.trading.infrastructure.contract_chain import MainContractMap

        mapping = MainContractMap(
            {
                "rb": {
                    "2026-01-05": "rb2605",
                    "2026-01-06": "rb2605",
                    "2026-01-07": "rb2610",
                    "2026-01-08": "rb2610",
                }
            }
        )
        assert mapping.contract_for("rb", date(2026, 1, 5)) == "rb2605"
        assert mapping.contract_for("rb", date(2026, 1, 6)) == "rb2605"
        assert mapping.contract_for("rb", date(2026, 1, 7)) == "rb2610"
        assert mapping.roll_days("rb") == [date(2026, 1, 5), date(2026, 1, 7)]

    def test_bad_contract_ignored(self) -> None:
        from datetime import date

        from futures_trading.trading.infrastructure.contract_chain import MainContractMap

        mapping = MainContractMap({"rb": {"2026-01-05": "RBL8", "2026-01-06": "rb2610"}})
        assert mapping.contract_for("rb", date(2026, 1, 5)) is None
        assert mapping.contract_for("rb", date(2026, 1, 6)) == "rb2610"


class TestRecoverOrphanPending:
    """F-15：PG PENDING 但 Redis 队列无消息的孤儿任务必须在启动时接管。"""

    async def _seed(self, db, run_id: str, *, created_at: datetime, **kwargs) -> None:
        from futures_trading.trading.infrastructure.persistence.models import BacktestRun

        async with db.session() as session:
            session.add(
                BacktestRun(
                    run_id=run_id,
                    strategy_id="TREND_ATR",
                    param_version=1,
                    universe=["rb"],
                    interval_minutes=1440,
                    start_date=created_at,
                    end_date=created_at,
                    status="PENDING",
                    created_at=created_at,
                    request={"symbols": ["rb"], "interval": "day"},
                    **kwargs,
                )
            )

    async def test_recovers_only_stale_unquoted_pending(
        self, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from futures_trading.trading.application import backtest_service as service

        monkeypatch.setattr(service, "database", db)
        now = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
        old = now - timedelta(minutes=120)
        await self._seed(db, "orphan", created_at=old)
        await self._seed(db, "queued", created_at=old)
        await self._seed(db, "fresh", created_at=now)
        await self._seed(db, "cancelled", created_at=old, cancel_requested=True)

        requeue = await service.recover_pending_not_queued(
            queued={"queued"}, now=now
        )
        assert requeue == ["orphan"]

        from sqlalchemy import select

        from futures_trading.trading.infrastructure.persistence.models import BacktestRun

        async with db.session() as session:
            rows = {
                row.run_id: row
                for row in (await session.execute(select(BacktestRun))).scalars().all()
            }
        assert rows["orphan"].status == "PENDING"
        assert rows["orphan"].retry_count == 1
        assert "未入队" in (rows["orphan"].error or "")
        assert rows["queued"].retry_count == 0
        assert rows["fresh"].retry_count == 0
        assert rows["cancelled"].status == "CANCELLED"

    async def test_retry_limit_marks_failed(
        self, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from futures_trading.trading.application import backtest_service as service

        monkeypatch.setattr(service, "database", db)
        now = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
        await self._seed(
            db,
            "exhausted",
            created_at=now - timedelta(minutes=120),
            retry_count=service.MAX_RETRIES,
        )
        assert await service.recover_pending_not_queued(queued=set(), now=now) == []

        from sqlalchemy import select

        from futures_trading.trading.infrastructure.persistence.models import BacktestRun

        async with db.session() as session:
            row = (
                await session.execute(
                    select(BacktestRun).where(BacktestRun.run_id == "exhausted")
                )
            ).scalar_one()
        assert row.status == "FAILED"
