"""tick final 落盘、覆盖与开关矩阵测试（自 test_tq_stream_tick_forming 拆出）。

覆盖 T1：``source=tick`` 先落盘后发布、contract 注入、``persist=False``、
无成交/空 contract 不写、落盘失败可观测、TQ provisional 不入队。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.processes.bar_persist import persist_tick_bar
from futures_trading.processes.tick_final import (
    LateBarLogReporter,
    TickFinalState,
    _emit_tick_final,
    _should_persist_tick_derived,
)
from futures_trading.processes.tq_stream import (
    _payload_from_bar,
    _queue_persist_bars,
)
from futures_trading.trading.infrastructure.market_data import parquet_store
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    MultiIntervalAggregator,
    interval_name,
)
from futures_trading.trading.infrastructure.market_data.bar_aggregator import (
    BarAggregator,
)
from tests.support.tick_bars import make_minute_bar as _minute_bar
from tests.support.tick_bars import make_tick as _tick


class TestTickProvisionalPersistence:
    """session 末根 tick provisional 落盘 + 读端过滤。"""

    def test_tick_provisional_queued_only_with_explicit_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        pending: dict[tuple[str, str, str], list[Bar]] = {}
        tick = replace(
            _minute_bar(datetime(2026, 11, 10, 14, 59), 3500), provisional=True
        )

        # 默认旧行为：任何 provisional 都不入队
        assert _queue_persist_bars(pending, "rb", "1m", [tick], source="tick") == 0
        assert pending == {}
        # 显式允许 tick 才入队（source=tick）
        assert (
            _queue_persist_bars(
                pending,
                "rb",
                "1m",
                [tick],
                source="tick",
                allow_provisional_tick=True,
            )
            == 1
        )
        assert list(pending) == [("rb", "1m", "tick")]

        parquet_store.append_bars(
            pending[("rb", "1m", "tick")],
            "rb",
            "1m",
            skip_existing=True,
            source="tick",
        )
        kept = parquet_store.load_bars("rb", "1m", include_provisional=True)
        assert kept is not None and len(kept) == 1
        assert kept[0].ts == tick.ts
        assert kept[0].final is True and kept[0].provisional is True
        # 策略/回测默认入口不消费 tick provisional
        assert parquet_store.load_bars("rb", "1m") == []

    def test_tq_provisional_still_never_queued(self) -> None:
        pending: dict[tuple[str, str, str], list[Bar]] = {}
        tq_provisional = replace(
            _minute_bar(datetime(2026, 11, 10, 14, 59), 3500), provisional=True
        )
        assert (
            _queue_persist_bars(
                pending,
                "rb",
                "1m",
                [tq_provisional],
                source="tq",
                allow_provisional_tick=True,
            )
            == 0
        )
        assert pending == {}

    def test_missing_contract_gap_reported_once_and_cleared_by_tq(self) -> None:
        state = TickFinalState()
        last = _minute_bar(datetime(2026, 11, 10, 14, 59))
        assert state.should_report_missing_contract(last)
        state.mark_missing_contract(last)
        assert not state.should_report_missing_contract(last)
        # TQ final 到达后不再保留空 contract 标记
        state.note_tq_final(_minute_bar(datetime(2026, 11, 10, 14, 59), 3505))
        assert state.should_report_missing_contract(last)


def _session_end_tick_bar(volume_delta: int) -> tuple[Bar, Any]:
    """用真实 BarAggregator 产出一根 session 末根 tick bar（contract 为空）。

    真实 tick 聚合器不持有合约字段，``_emit_tick_final`` 必须注入 contract；
    这里刻意走聚合器而不是手工 ``Bar(contract=...)``，防止测试掩盖缺陷。
    """
    agg = BarAggregator("rb", 1)
    agg.on_tick(_tick(datetime(2026, 11, 10, 14, 59, 0), "3500", volume=1000))
    agg.on_tick(
        _tick(datetime(2026, 11, 10, 14, 59, 30), "3502", volume=1000 + volume_delta)
    )
    bar = agg.flush()
    assert bar is not None
    assert bar.contract == ""
    return bar, agg.tick_coverage()


class _EmitTickFinalHarness:
    """``_emit_tick_final`` 集成测试依赖替身。

    ``_publish_aggregated`` 是 run 内闭包，这里按其真实顺序（先落盘后发布）
    复刻 tick 派生分支，并复用生产判定 ``_should_persist_tick_derived``。
    """

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        persist: bool = True,
        contract: str = "rb2701",
        fail_write: bool = False,
        warm_contract: str = "",
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        self.tmp_path = tmp_path
        self.persist = persist
        self.contract = contract
        self.fail_write = fail_write
        self.events: list[tuple[str, str]] = []
        self.persisted: list[tuple[Bar, str]] = []
        self.published: list[tuple[str, dict]] = []
        self.aggregated: list[dict[str, Any]] = []
        self.gaps: list[tuple[dict[str, Any], str]] = []
        self.failures: list[str] = []
        self.state = TickFinalState()
        self.last_final_dt: dict[str, datetime] = {}
        self.aggregator = self._warm_aggregator(warm_contract)

    def _warm_aggregator(self, warm_contract: str) -> MultiIntervalAggregator:
        """预热 14:30–14:58 的 1m，确保末根会触发完整派生桶 final。"""
        aggregator = MultiIntervalAggregator("rb")
        for minute in range(30, 59):
            aggregator.on_final(
                replace(
                    _minute_bar(datetime(2026, 11, 10, 14, minute)),
                    contract=warm_contract,
                )
            )
        # 启动截断缺口与迟到记录与本节断言无关
        aggregator.pop_gaps()
        aggregator.pop_late_bars()
        return aggregator

    def _persist_bar(self, bar: Bar, interval: str) -> int:
        self.events.append(("persist", interval))
        self.persisted.append((bar, interval))
        if self.fail_write:
            self.failures.append("disk full")
            return 0
        return persist_tick_bar(bar, interval, on_error=self.failures.append)

    def _publish(self, name: str, payload: dict) -> None:
        self.events.append(("publish", name))
        self.published.append((name, payload))

    def _mark_data_gap(self, payload: dict, *, source: str) -> None:
        self.gaps.append((payload, source))

    def _publish_aggregated(
        self,
        symbol: str,
        contract: str,
        bars: list[Bar],
        pending: dict[tuple[str, str, str], list[Bar]],
        *,
        now: datetime | None = None,
        persist_provisional_tick: bool = False,
    ) -> None:
        self.aggregated.append(
            {
                "symbol": symbol,
                "contract": contract,
                "bars": bars,
                "persist_provisional_tick": persist_provisional_tick,
            }
        )
        _ = (pending, now)  # 签名对齐 run 内闭包；tick 路径不消费
        for item in bars:
            if _should_persist_tick_derived(
                item,
                persist=self.persist,
                persist_provisional_tick=persist_provisional_tick,
            ):
                self._persist_bar(item, interval_name(item.interval_minutes))
            self._publish(f"md.bar.{symbol}", _payload_from_bar(item, contract))

    def emit(self, bar: Bar, coverage: Any) -> None:
        _emit_tick_final(
            bar,
            {},
            coverage,
            datetime(2026, 11, 10, 15, 0, 5),
            state=self.state,
            contract_for=lambda _symbol: self.contract,
            persist=self.persist,
            persist_bar=self._persist_bar,
            publish=self._publish,
            mark_data_gap=self._mark_data_gap,
            ensure_aggregator=lambda _symbol: self.aggregator,
            publish_aggregated=self._publish_aggregated,
            record_late_bars=lambda *_args, **_kwargs: None,
            late_reporter=LateBarLogReporter(),
            mark_derived_dirty=lambda *_args, **_kwargs: None,
            last_final_dt=self.last_final_dt,
            payload_from_bar=_payload_from_bar,
            tq_window=200,
        )


class TestEmitTickFinalIntegration:
    """2026-12-11 review：tick 末根落盘/发布顺序、contract 注入与失败路径。"""

    def test_persists_1m_and_derived_with_contract_before_publish(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _EmitTickFinalHarness(tmp_path, monkeypatch)
        bar, coverage = _session_end_tick_bar(volume_delta=4)

        harness.emit(bar, coverage)

        assert harness.persisted[0][1] == "1m"
        persisted_1m = harness.persisted[0][0]
        assert persisted_1m.contract == "rb2701"
        assert persisted_1m.final is True and persisted_1m.provisional is True
        # 先落盘后发布：1m 写入必须早于同根 canonical 发布
        assert harness.events[:2] == [
            ("persist", "1m"),
            ("publish", "md.bar.rb"),
        ]

        derived = [(item, name) for item, name in harness.persisted if name != "1m"]
        assert derived, "session 末根应驱动派生桶落盘"
        assert all(item.contract == "rb2701" for item, _ in derived)

        # 1m 落盘行 series/contract 非空（空 contract 会让换月末根回退旧合约）
        frame_1m = parquet_store.load_bars_df("rb", "1m")
        assert frame_1m is not None
        last = frame_1m.iloc[-1]
        assert last["series"] == "rb2701"
        assert last["contract"] == "rb2701"
        assert last["source"] == "tick"
        assert float(last["volume"]) == 4.0

        # 派生桶 contract 来自 1m（这里预热 1m 故意为空，只有 tick 末根注入）
        for interval in {name for _, name in derived}:
            frame = parquet_store.load_bars_df("rb", interval)
            assert frame is not None
            assert (frame["series"].astype(str) != "").all()
            assert (frame["contract"].astype(str) != "").all()
            assert set(frame["source"]) == {"tick"}

    def test_persist_disabled_writes_neither_1m_nor_derived(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _EmitTickFinalHarness(tmp_path, monkeypatch, persist=False)
        bar, coverage = _session_end_tick_bar(volume_delta=4)

        harness.emit(bar, coverage)

        assert harness.persisted == []
        assert harness.aggregated
        assert harness.aggregated[0]["persist_provisional_tick"] is False
        assert not (tmp_path / "bars").exists()
        # 不落盘仍发布展示
        assert harness.published[0][0] == "md.bar.rb"

    def test_no_trade_tick_is_not_persisted_and_reports_gap_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _EmitTickFinalHarness(tmp_path, monkeypatch)
        bar, coverage = _session_end_tick_bar(volume_delta=0)

        harness.emit(bar, coverage)

        assert harness.persisted == []
        assert harness.published == []
        assert harness.aggregated == []
        assert [source for _, source in harness.gaps] == ["tick_no_trade"]
        # 未登记 final：后续同桶真实成交 tick 仍可重试
        assert harness.state.should_emit(bar)

        harness.emit(bar, coverage)
        assert len(harness.gaps) == 1

    def test_missing_contract_skips_persist_and_reports_gap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _EmitTickFinalHarness(tmp_path, monkeypatch, contract="")
        bar, coverage = _session_end_tick_bar(volume_delta=4)

        harness.emit(bar, coverage)

        assert harness.persisted == []
        assert harness.published == []
        assert [source for _, source in harness.gaps] == ["tick_no_contract"]
        assert harness.state.should_emit(bar)

    def test_write_failure_still_publishes_and_is_observable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _EmitTickFinalHarness(tmp_path, monkeypatch, fail_write=True)
        bar, coverage = _session_end_tick_bar(volume_delta=4)

        harness.emit(bar, coverage)

        assert harness.failures
        assert set(harness.failures) == {"disk full"}
        # 落盘失败不得静默、也不得阻断 Redis 展示
        assert harness.published[0][0] == "md.bar.rb"
        assert not (tmp_path / "bars").exists()


class TestShouldPersistTickDerived:
    """派生 tick 落盘的开关矩阵（persist + provisional/partial 语义）。"""

    def test_only_tick_provisional_with_global_persist(self) -> None:
        tick = replace(_minute_bar(datetime(2026, 11, 10, 14, 59)), provisional=True)
        assert _should_persist_tick_derived(
            tick, persist=True, persist_provisional_tick=True
        )
        assert not _should_persist_tick_derived(
            tick, persist=False, persist_provisional_tick=True
        )
        assert not _should_persist_tick_derived(
            tick, persist=True, persist_provisional_tick=False
        )

    def test_partial_or_tq_final_is_never_tick_persisted(self) -> None:
        base = _minute_bar(datetime(2026, 11, 10, 14, 59))
        partial = replace(base, provisional=True, partial=True)
        tq_final = replace(base, final=True)
        forming = replace(base, provisional=True, final=False)
        for bar in (partial, tq_final, forming):
            assert not _should_persist_tick_derived(
                bar, persist=True, persist_provisional_tick=True
            )
