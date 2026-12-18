"""TQ 日线定向回退单测：source/contract、映射缺失不写、不覆旧行、超时/熔断/预算、日期过滤。"""

from __future__ import annotations

import time
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from futures_trading.common.beijing_time import CST
from futures_trading.trading.infrastructure.market_data import parquet_store
from futures_trading.trading.infrastructure.market_data.contract_chain import MainContractMap
from scripts.data import tq_day_backfill

DAY = date(2026, 12, 17)
NOW = datetime(2026, 12, 18, 16, 30)


class _TqDayFakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _TqDayApi:
    def __init__(
        self,
        frames: dict[str, pd.DataFrame] | None = None,
        *,
        timeout: bool = False,
        clock: _TqDayFakeClock | None = None,
        step_seconds: float = 0.0,
    ) -> None:
        self.frames = frames or {}
        self.timeout = timeout
        self.clock = clock
        self.step_seconds = step_seconds
        self.calls: list[tuple[str, int, int | None]] = []
        self.closed = False

    def get_kline_serial(self, symbol: str, seconds: int, *, data_length: int | None = None) -> pd.DataFrame:
        self.calls.append((symbol, seconds, data_length))
        if self.clock is not None:
            self.clock.advance(self.step_seconds)
        if self.timeout:
            raise TimeoutError("simulated timeout")
        return self.frames[symbol]

    def close(self) -> None:
        self.closed = True


class _TqDayWaitApi:
    """首帧为 NaN 占位，wait_update 后填满（模拟 TQ 首次 K 线未到）。"""

    def __init__(self, placeholder: pd.DataFrame, filled: pd.DataFrame) -> None:
        self.frame = placeholder
        self._filled = filled
        self.deadlines: list[float | None] = []

    def get_kline_serial(self, _symbol: str, _seconds: int, **_kwargs: int | None) -> pd.DataFrame:
        return self.frame

    def wait_update(self, deadline: float | None = None) -> bool:
        self.deadlines.append(deadline)
        for column in self._filled.columns:
            self.frame[column] = self._filled[column]
        return False


def _tq_day_ns(day: date) -> int:
    """TQ 日线 UTC 16:00（前一自然日）→ CST 目标交易日 00:00。"""
    stamp = pd.Timestamp(day.isoformat()).tz_localize(CST.key).tz_convert("UTC")
    return int(stamp.value)


def _tq_day_frame(rows: list[tuple[date, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "datetime": _tq_day_ns(day),
                "open": price,
                "high": price + 2,
                "low": price - 2,
                "close": price + 1,
                "volume": 10.0,
                "close_oi": 100.0,
            }
            for day, price in rows
        ]
    )


def _tq_day_mapping() -> MainContractMap:
    return MainContractMap(
        {
            "rb": {"2026-12-17": "rb2701"},
            "hc": {"2026-12-17": "hc2701"},
            "cu": {"2026-12-17": "cu2701"},
        }
    )


@pytest.fixture
def tq_day_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    return tmp_path


def _read_day(root: Path, symbol: str = "rb") -> pd.DataFrame:
    return pd.read_parquet(root / "bars" / "day" / f"{symbol}.parquet")


class TestTqDayBackfill:
    def test_success_writes_only_target_day_with_tq_source_and_concrete_contract(self, tq_day_root: Path) -> None:
        frame = _tq_day_frame([(date(2026, 12, 16), 3000), (DAY, 3100), (date(2026, 12, 18), 3200)])
        api = _TqDayApi({"KQ.m@SHFE.rb": frame})

        counts = tq_day_backfill.run(
            ["rb"], DAY, api=api, contract_map=_tq_day_mapping(), clock=_TqDayFakeClock(), now=NOW
        )

        assert counts["filled"] == 1 and counts["deferred"] == 0
        assert api.calls == [("KQ.m@SHFE.rb", 86400, 60)]
        frame_out = _read_day(tq_day_root)
        assert len(frame_out) == 1
        row = frame_out.iloc[0]
        assert pd.Timestamp(row["ts"]) == pd.Timestamp("2026-12-17 00:00")
        assert row["source"] == "tq"
        assert row["contract"] == "rb2701"
        assert row["series"] == "rb2701"
        assert float(row["open"]) == 3100.0
        assert int(row["interval_minutes"]) == 1440

    def test_missing_mapping_is_fail_closed_without_fetch_or_write(self, tq_day_root: Path) -> None:
        api = _TqDayApi({"KQ.m@SHFE.rb": _tq_day_frame([(DAY, 3100)])})

        counts = tq_day_backfill.run(
            ["rb"], DAY, api=api, contract_map=MainContractMap({}), clock=_TqDayFakeClock(), now=NOW
        )

        assert counts["contract_missing"] == 1
        assert counts["deferred"] == 1
        assert api.calls == []
        assert not (tq_day_root / "bars" / "day" / "rb.parquet").exists()

    def test_existing_target_row_is_never_overwritten(self, tq_day_root: Path) -> None:
        path = tq_day_root / "bars" / "day" / "rb.parquet"
        path.parent.mkdir(parents=True)
        pd.DataFrame(
            {
                "symbol": ["rb"],
                "interval_minutes": [1440],
                "ts": pd.to_datetime(["2026-12-17"]),
                "open": [1.0],
                "high": [1.0],
                "low": [1.0],
                "close": [1.0],
                "volume": [1.0],
                "open_interest": [1.0],
                "series": ["rb2701"],
                "contract": ["rb2701"],
                "source": ["tdx"],
            }
        ).to_parquet(path, index=False)
        api = _TqDayApi({"KQ.m@SHFE.rb": _tq_day_frame([(DAY, 3100)])})

        counts = tq_day_backfill.run(
            ["rb"], DAY, api=api, contract_map=_tq_day_mapping(), clock=_TqDayFakeClock(), now=NOW
        )

        assert counts["existing"] == 1
        assert api.calls == []
        row = _read_day(tq_day_root).iloc[0]
        assert row["source"] == "tdx"
        assert float(row["open"]) == 1.0

    def test_two_consecutive_timeouts_break_batch_and_defer_rest(self, tq_day_root: Path) -> None:
        clock = _TqDayFakeClock()
        api = _TqDayApi(timeout=True, clock=clock, step_seconds=45)

        counts = tq_day_backfill.run(
            ["rb", "hc", "cu"],
            DAY,
            api=api,
            contract_map=_tq_day_mapping(),
            clock=clock,
            now=NOW,
        )

        assert len(api.calls) == 2
        assert counts["timeout"] == 2
        assert counts["breaker"] == 1
        assert counts["deferred"] == 3
        for symbol in ("rb", "hc", "cu"):
            assert not (tq_day_root / "bars" / "day" / f"{symbol}.parquet").exists()

    def test_batch_budget_stops_remaining_symbols(self, tq_day_root: Path) -> None:
        clock = _TqDayFakeClock()
        frames = {f"KQ.m@SHFE.{symbol}": _tq_day_frame([(DAY, 3100.0)]) for symbol in ("rb", "hc", "cu")}
        api = _TqDayApi(frames, clock=clock, step_seconds=200)

        counts = tq_day_backfill.run(
            ["rb", "hc", "cu"],
            DAY,
            api=api,
            contract_map=_tq_day_mapping(),
            clock=clock,
            budget_seconds=300,
            now=NOW,
        )

        assert len(api.calls) == 2
        assert counts["filled"] == 2
        assert counts["budget_exceeded"] == 1
        assert counts["deferred"] == 1
        assert not (tq_day_root / "bars" / "day" / "cu.parquet").exists()

    def test_previous_day_mapping_is_not_used_for_target_day(self, tq_day_root: Path) -> None:
        api = _TqDayApi({"KQ.m@SHFE.rb": _tq_day_frame([(DAY, 3100)])})
        mapping = MainContractMap({"rb": {"2026-12-16": "rb2701"}})

        counts = tq_day_backfill.run(["rb"], DAY, api=api, contract_map=mapping, clock=_TqDayFakeClock(), now=NOW)

        assert counts["contract_missing"] == 1
        assert counts["deferred"] == 1
        assert api.calls == []
        assert not (tq_day_root / "bars" / "day" / "rb.parquet").exists()

    def test_wait_update_fills_placeholder_before_select(self) -> None:
        placeholder = pd.DataFrame(
            [
                {
                    "datetime": _tq_day_ns(DAY),
                    "open": float("nan"),
                    "high": float("nan"),
                    "low": float("nan"),
                    "close": float("nan"),
                    "volume": float("nan"),
                    "close_oi": float("nan"),
                }
            ]
        )
        api = _TqDayWaitApi(placeholder, _tq_day_frame([(DAY, 3100)]))
        before = time.time()

        bar, reason = tq_day_backfill.fetch_day_bar(api, "rb", DAY, "rb2701", now=NOW)

        after = time.time()
        assert reason == ""
        assert bar is not None
        assert bar.ts == datetime(2026, 12, 17)
        assert len(api.deadlines) == 1
        deadline = api.deadlines[0]
        assert deadline is not None
        assert before + tq_day_backfill.TQ_DAY_WAIT_TIMEOUT_SECONDS <= deadline
        assert deadline <= after + tq_day_backfill.TQ_DAY_WAIT_TIMEOUT_SECONDS

    def test_invalid_close_oi_is_deferred_not_raised(self, tq_day_root: Path) -> None:
        frame = _tq_day_frame([(DAY, 3100)])
        frame["close_oi"] = "not-a-number"
        api = _TqDayApi({"KQ.m@SHFE.rb": frame})

        counts = tq_day_backfill.run(
            ["rb"], DAY, api=api, contract_map=_tq_day_mapping(), clock=_TqDayFakeClock(), now=NOW
        )

        assert counts["failed"] == 1
        assert counts["deferred"] == 1
        assert not (tq_day_root / "bars" / "day" / "rb.parquet").exists()

    def test_unlisted_fetch_exception_is_deferred(self, tq_day_root: Path) -> None:
        class _UnlistedFetchError(Exception):
            pass

        def _boom(_symbol: str, _contract: str) -> tuple[object, str]:
            raise _UnlistedFetchError("unexpected")

        counts = tq_day_backfill.run(
            ["rb"],
            DAY,
            api=_TqDayApi(),
            contract_map=_tq_day_mapping(),
            fetcher=_boom,
            clock=_TqDayFakeClock(),
            now=NOW,
        )

        assert counts["failed"] == 1
        assert counts["deferred"] == 1
        assert not (tq_day_root / "bars" / "day" / "rb.parquet").exists()

    def test_wrong_day_rows_are_not_written(self, tq_day_root: Path) -> None:
        frame = _tq_day_frame([(date(2026, 12, 16), 3000), (date(2026, 12, 18), 3200)])
        api = _TqDayApi({"KQ.m@SHFE.rb": frame})

        counts = tq_day_backfill.run(
            ["rb"], DAY, api=api, contract_map=_tq_day_mapping(), clock=_TqDayFakeClock(), now=NOW
        )

        assert counts["missing_target"] == 1
        assert counts["deferred"] == 1
        assert not (tq_day_root / "bars" / "day" / "rb.parquet").exists()
