"""finalize_last_bar：目标单根校验、零量接受、幂等、NO_SOURCE、KQ.m 拒绝。

不连真实 TQ/Redis/生产数据：取数、dirty、appender、source_reader 全部注入；
真实落盘只在 tmp_path 的 Parquet 上验证幂等与 tick 覆盖。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from redis.exceptions import RedisError

from futures_trading.common.beijing_time import CST
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.infrastructure.market_data import parquet_store
from futures_trading.trading.infrastructure.market_data.contract_chain import (
    MainContractMap,
)
from futures_trading.trading.infrastructure.trading_sessions import static_sessions
from scripts.data import finalize_last_bar as script

TARGET = datetime(2026, 12, 10, 14, 59)
DAY = datetime(2026, 12, 10)


def _epoch(ts: datetime) -> int:
    return int(pd.Timestamp(ts).tz_localize(CST.key).tz_convert("UTC").value)


def _tq_frame(
    rows: list[tuple[datetime, float, float, float, float, float]],
) -> pd.DataFrame:
    """rows: (ts, open, high, low, close, volume)。"""
    return pd.DataFrame(
        [
            {
                "datetime": _epoch(ts),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
                "close_oi": 100,
            }
            for ts, open_, high, low, close, volume in rows
        ]
    )


def _final_bar(ts: datetime, *, volume: str = "12", provisional: bool = False) -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=1,
        ts=ts,
        open=Price(Decimal("3500")),
        high=Price(Decimal("3505")),
        low=Price(Decimal("3495")),
        close=Price(Decimal("3502")),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal("100")),
        contract="rb2601",
        final=True,
        provisional=provisional,
    )


class _Dirty:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[str, datetime]] = []
        self.fail = fail

    def __call__(self, _client: Any, symbol: str, **kwargs: Any) -> None:
        if self.fail:
            raise RedisError("redis down")
        self.calls.append((symbol, kwargs["late_ts"]))


class TestSessionTargets:
    """session 末根目标：商品补 10:14，CFFEX/国债目标不变。"""

    def test_commodity_short_break_end_is_1014(self) -> None:
        targets = script._session_targets_for_day(static_sessions("rb"), DAY)

        assert DAY.replace(hour=10, minute=14) in targets
        assert DAY.replace(hour=10, minute=15) not in targets
        assert DAY.replace(hour=11, minute=29) in targets
        assert DAY.replace(hour=14, minute=59) in targets

    def test_is_close_target_commodity_1014_yes_1015_no(self) -> None:
        def _checker(_day: Any) -> bool:
            return True

        assert script.is_close_target(
            "rb", DAY.replace(hour=10, minute=14), trading_day_checker=_checker
        )
        assert not script.is_close_target(
            "rb", DAY.replace(hour=10, minute=15), trading_day_checker=_checker
        )
        assert script.is_close_target(
            "rb", DAY.replace(hour=11, minute=29), trading_day_checker=_checker
        )

    def test_cffex_session_targets_are_unchanged(self) -> None:
        targets = script._session_targets_for_day(static_sessions("IF"), DAY)

        assert DAY.replace(hour=11, minute=29) in targets
        assert DAY.replace(hour=14, minute=59) in targets
        assert DAY.replace(hour=10, minute=14) not in targets

        def _checker(_day: Any) -> bool:
            return True

        assert script.is_close_target(
            "IF", DAY.replace(hour=11, minute=29), trading_day_checker=_checker
        )
        assert not script.is_close_target(
            "IF", DAY.replace(hour=10, minute=14), trading_day_checker=_checker
        )

    def test_cffex_treasury_last_bar_is_1514(self) -> None:
        targets = script._session_targets_for_day(static_sessions("T"), DAY)

        assert DAY.replace(hour=11, minute=29) in targets
        assert DAY.replace(hour=15, minute=14) in targets
        assert DAY.replace(hour=10, minute=14) not in targets

    def test_session_end_targets_includes_1014_within_window(self) -> None:
        since = DAY.replace(hour=9, minute=30)
        until = DAY.replace(hour=15, minute=0)

        targets = script.session_end_targets(
            "rb", since, until, trading_day_checker=lambda _day: True
        )

        assert DAY.replace(hour=10, minute=14) in targets
        assert DAY.replace(hour=11, minute=29) in targets
        assert DAY.replace(hour=14, minute=59) in targets


class TestSelectTargetBar:
    def test_single_target_row_and_zero_volume_are_accepted(self) -> None:
        frame = _tq_frame(
            [
                (TARGET - timedelta(minutes=1), 1, 1, 1, 1, 5),
                (TARGET, 3500, 3505, 3495, 3502, 0),
            ]
        )

        bar, reason = script.select_target_bar(frame, "rb", TARGET, "rb2601")

        assert reason == ""
        assert bar is not None
        assert bar.ts == TARGET
        assert bar.volume == Quantity(Decimal("0"))
        assert bar.contract == "rb2601"

    def test_missing_target_ts_is_not_guessed(self) -> None:
        frame = _tq_frame([(TARGET - timedelta(minutes=1), 3500, 3500, 3500, 3500, 5)])

        bar, reason = script.select_target_bar(frame, "rb", TARGET, "rb2601")

        assert bar is None
        assert reason == "target_ts_missing"

    def test_non_positive_ohlc_is_rejected(self) -> None:
        frame = _tq_frame([(TARGET, 3500, 3505, 0, 3502, 5)])

        bar, reason = script.select_target_bar(frame, "rb", TARGET, "rb2601")

        assert bar is None
        assert reason == "ohlc_non_positive"


class TestConcreteContract:
    @pytest.mark.parametrize("contract", ["rb2601", "rb2701", "TA505"])
    def test_month_contracts_are_accepted(self, contract: str) -> None:
        assert script._is_concrete_contract(contract[:2], contract) is True

    @pytest.mark.parametrize(
        "contract",
        ["KQ.m@SHFE.rb", "RBL8", "rb888", "rb9999", "rb0"],
    )
    def test_continuous_codes_are_rejected(self, contract: str) -> None:
        assert script._is_concrete_contract("rb", contract) is False

    def test_fetch_rejects_missing_mapping_without_tq_call(self) -> None:
        class _Api:
            calls = 0

            def get_kline_serial(self, *_args: object, **_kwargs: object) -> Any:
                self.calls += 1
                raise AssertionError("映射缺失时不得取数")

        api = _Api()
        bar, reason = script.fetch_target_bar(
            api,
            "rb",
            TARGET,
            contract_map=MainContractMap({}),
            now=TARGET + timedelta(hours=6),
        )

        assert bar is None
        assert reason == "contract_missing"
        assert api.calls == 0


class TestKlineWindow:
    """TQ 序列长度按目标回看计算；12h 目标必须覆盖，超出上限拒绝。"""

    def test_twelve_hour_lookback_is_covered(self) -> None:
        length = script._kline_data_length(TARGET, TARGET + timedelta(hours=12))

        assert length is not None
        assert length >= 12 * 60
        assert length == script.TQ_KLINE_MIN_LENGTH

    def test_target_beyond_tq_limit_is_rejected(self) -> None:
        assert (
            script._kline_data_length(TARGET, TARGET + timedelta(days=8)) is None
        )

    def test_fetch_passes_computed_length_and_rejects_beyond_window(self) -> None:
        mapping = MainContractMap({"rb": {"2026-12-01": "rb2601"}})

        class _Api:
            def __init__(self) -> None:
                self.kwargs: dict[str, object] = {}

            def get_kline_serial(
                self, _symbol: str, _seconds: int, **kwargs: object
            ) -> Any:
                self.kwargs = kwargs
                return None

        api = _Api()
        bar, reason = script.fetch_target_bar(
            api, "rb", TARGET, contract_map=mapping, now=TARGET + timedelta(hours=12)
        )
        assert bar is None
        assert reason == "tq_empty"
        assert api.kwargs["data_length"] == script.TQ_KLINE_MIN_LENGTH

        api.kwargs = {}
        bar, reason = script.fetch_target_bar(
            api, "rb", TARGET, contract_map=mapping, now=TARGET + timedelta(days=8)
        )
        assert bar is None
        assert reason == "target_out_of_window"
        assert api.kwargs == {}


class TestFinalizeTarget:
    def test_existing_final_source_is_never_overwritten(self) -> None:
        for source in ("tq", "ctp", "tdx"):
            appender_calls: list[Any] = []
            result = script.finalize_target(
                "rb",
                TARGET,
                client=object(),
                fetcher=lambda *_a: (_ for _ in ()).throw(
                    AssertionError("已有定稿不得取数")
                ),
                source_reader=lambda *_a, src=source: src,
                dirty_writer=_Dirty(),
                appender=lambda *a, calls=appender_calls, **_kwargs: calls.append(a) or 1,
            )
            assert result == "existing"
            assert appender_calls == []

    def test_dirty_failure_never_writes_bar(self) -> None:
        appender_calls: list[Any] = []
        result = script.finalize_target(
            "rb",
            TARGET,
            client=object(),
            fetcher=lambda *_a: (_final_bar(TARGET), ""),
            source_reader=lambda *_a: None,
            dirty_writer=_Dirty(fail=True),
            appender=lambda *a, calls=appender_calls, **_kwargs: calls.append(a) or 1,
        )

        assert result == "dirty_failed"
        assert appender_calls == []

    def test_append_not_visible_reports_failure_without_pending(self) -> None:
        result = script.finalize_target(
            "rb",
            TARGET,
            client=object(),
            fetcher=lambda *_a: (_final_bar(TARGET), ""),
            source_reader=lambda *_a: None,
            dirty_writer=_Dirty(),
            appender=lambda *_a, **_k: 0,
        )

        assert result == "append_failed"

    def test_real_parquet_is_idempotent_and_overwrites_tick(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [_final_bar(TARGET, volume="10", provisional=True)], "rb", "1m", source="tick"
        )
        assert parquet_store.bar_source_at("rb", "1m", TARGET) == "tick"

        dirty = _Dirty()
        kwargs: dict[str, Any] = {
            "client": object(),
            "fetcher": lambda *_a: (_final_bar(TARGET, volume="0"), ""),
            "source_reader": parquet_store.bar_source_at,
            "dirty_writer": dirty,
            "appender": parquet_store.append_bars,
        }
        assert script.finalize_target("rb", TARGET, **kwargs) == "done"
        assert script.finalize_target("rb", TARGET, **kwargs) == "existing"

        frame = pd.read_parquet(tmp_path / "bars" / "1m" / "rb.parquet")
        rows = frame.loc[pd.to_datetime(frame["ts"]) == pd.Timestamp(TARGET)]
        assert len(rows) == 1
        assert rows.iloc[0]["source"] == "tq"
        # finalizer 补的末根同样 series=contract（future 写入回归，不留空 series）。
        assert rows.iloc[0]["series"] == "rb2601"
        assert rows.iloc[0]["contract"] == "rb2601"
        assert dirty.calls == [("rb", TARGET)]


class TestRunOnce:
    def test_no_source_symbols_are_skipped_without_connections(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom() -> Any:
            raise AssertionError("无目标时不得建 Redis/TQ 连接")

        monkeypatch.setattr(script, "_redis_client", _boom)
        monkeypatch.setattr(script, "_open_api", _boom)

        counts = script.run_once(symbols=["jr"])

        assert counts == {}

    def test_no_targets_exits_without_connections(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom() -> Any:
            raise AssertionError("无目标时不得建 Redis/TQ 连接")

        monkeypatch.setattr(script, "_redis_client", _boom)
        monkeypatch.setattr(script, "_open_api", _boom)
        monkeypatch.setattr(script, "session_end_targets", lambda *_a, **_k: [])

        assert script.run_once(symbols=["rb"]) == {}

    def test_only_missing_targets_are_fetched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        complete = TARGET - timedelta(hours=4)
        missing = TARGET
        monkeypatch.setattr(
            script, "session_end_targets", lambda *_a, **_k: [complete, missing]
        )
        state: dict[datetime, str | None] = {complete: "tq", missing: None}
        fetched: list[datetime] = []
        dirty = _Dirty()

        def fetcher(_symbol: str, target: datetime) -> tuple[Bar | None, str]:
            fetched.append(target)
            return _final_bar(target), ""

        def appender(
            bars: list[Bar], _symbol: str, _interval: str, **_kwargs: Any
        ) -> int:
            state[bars[0].ts] = "tq"
            return 1

        counts = script.run_once(
            symbols=["rb"],
            client=object(),
            fetcher=fetcher,
            source_reader=lambda _s, _i, ts: state.get(ts),
            dirty_writer=dirty,
            appender=appender,
        )

        assert fetched == [missing]
        assert counts["checked"] == 2
        assert counts["done"] == 1
        assert dirty.calls == [("rb", missing)]

    def test_manual_target_rejects_non_close_ts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(script, "is_close_target", lambda *_a, **_k: False)

        counts = script.run_once(symbols=["rb"], target_ts=TARGET)

        assert counts == {"invalid_target": 1}

    def test_failed_fetch_is_counted_by_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(script, "session_end_targets", lambda *_a, **_k: [TARGET])

        counts = script.run_once(
            symbols=["rb"],
            client=object(),
            fetcher=lambda *_a: (None, "tq_error:timeout"),
            source_reader=lambda *_a: None,
            dirty_writer=_Dirty(),
            appender=lambda *_a, **_k: 1,
        )

        assert counts["skip:tq_error"] == 1
        assert script._has_failures(counts) is True


def test_main_without_target_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(script, "run_once", lambda **_kwargs: {})
    assert script.main(["--symbols", "rb"]) == 0


@pytest.mark.parametrize(
    "counts",
    [
        {"checked": 1, "skip:tq_error": 1},
        {"checked": 1, "skip:contract_missing": 1},
        {"checked": 1, "skip:target_ts_missing": 1},
        {"checked": 1, "append_failed": 1},
        {"checked": 1, "dirty_failed": 1},
        {"tq_error": 1},
    ],
)
def test_main_returns_nonzero_when_targets_not_finalized(
    monkeypatch: pytest.MonkeyPatch, counts: dict[str, int]
) -> None:
    monkeypatch.setattr(script, "run_once", lambda **_kwargs: counts)

    assert script.main(["--symbols", "rb"]) == 1


def test_main_returns_zero_when_all_targets_finalized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        script, "run_once", lambda **_kwargs: {"checked": 1, "done": 1, "existing": 1}
    )

    assert script.main(["--symbols", "rb"]) == 0
