"""运行时：外部平仓成交对 ownership 的释放。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from tests.application._strategy_live_runtime_support import (
    _inject_ir_cost_model as _inject_ir_cost_model,
)
from tests.application._strategy_live_runtime_support import (
    _owned_runtime,
)

# C5：live 运行时内部统一 naive 北京本地时间（容器 TZ=Asia/Shanghai）；测试
# 按同一口径构造，避免 aware 时间掩盖生产链路的口径不一致。
BASE = datetime(2026, 1, 5, 9, 0)


class TestExternalCloseFill:
    """R-23.4：未登记 order_id 的手动/外部平仓成交按 symbol 扣减归属。"""

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_full_close_releases_ownership_and_emits_flat(self, kind: str) -> None:
        runtime = _owned_runtime(kind)
        events_before = len(runtime.events)
        changed = runtime.apply_external_close_fill(
            "rb", Decimal("1"), ts=BASE + timedelta(minutes=5), order_id="manual-1"
        )
        assert changed is True
        assert runtime.ownership_view == {}
        assert len(runtime.released_ownership) == 1
        released = [event for event in runtime.events[events_before:] if event.event_type == "OWNERSHIP_RELEASED"]
        assert len(released) == 1
        assert released[0].payload["release_reason"] == "FLAT"
        assert released[0].payload["external"] is True
        assert released[0].payload["order_id"] == "manual-1"
        assert released[0].rule_id == "s1"

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_partial_close_keeps_ownership_and_emits_reduced(self, kind: str) -> None:
        runtime = _owned_runtime(kind)
        events_before = len(runtime.events)
        changed = runtime.apply_external_close_fill(
            "rb", Decimal("0.6"), ts=BASE + timedelta(minutes=5), order_id="manual-2"
        )
        assert changed is True
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.4")
        assert runtime.released_ownership == ()
        events = runtime.events[events_before:]
        assert not any(event.event_type == "OWNERSHIP_RELEASED" for event in events)
        reduced = [event for event in events if event.event_type == "OWNERSHIP_REDUCED"]
        assert len(reduced) == 1
        assert reduced[0].payload["remaining_before"] == "1"
        assert reduced[0].payload["remaining_after"] == "0.4"
        assert reduced[0].payload["quantity"] == "0.6"
        assert reduced[0].payload["external"] is True

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_cumulative_fill_only_applies_delta(self, kind: str) -> None:
        """filled_quantity 是订单累计量：0.4→1 只扣 0.6，不重复扣 0.4。"""
        runtime = _owned_runtime(kind)
        ts = BASE + timedelta(minutes=5)
        assert runtime.apply_external_close_fill(
            "rb",
            Decimal("0.4"),
            ts=ts,
            order_id="manual-cum",
            filled_quantity=Decimal("0.4"),
            trade_id="trade-1",
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")
        events_before = len(runtime.events)
        assert runtime.apply_external_close_fill(
            "rb",
            Decimal("0.6"),
            ts=ts + timedelta(seconds=1),
            order_id="manual-cum",
            filled_quantity=Decimal("1"),
            trade_id="trade-2",
        )
        assert runtime.ownership_view == {}
        released = [event for event in runtime.events[events_before:] if event.event_type == "OWNERSHIP_RELEASED"]
        assert len(released) == 1
        assert released[0].payload["quantity"] == "0.6"
        assert released[0].payload["remaining_before"] == "0.6"

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_duplicate_fill_is_not_applied_twice(self, kind: str) -> None:
        """同一 trade.fill（同 order_id + 同累计量）重复投递不重复扣。"""
        runtime = _owned_runtime(kind)
        ts = BASE + timedelta(minutes=5)
        assert runtime.apply_external_close_fill(
            "rb",
            Decimal("0.4"),
            ts=ts,
            order_id="manual-dup",
            filled_quantity=Decimal("0.4"),
            trade_id="trade-dup",
        )
        events_before = len(runtime.events)
        assert not runtime.apply_external_close_fill(
            "rb",
            Decimal("0.4"),
            ts=ts + timedelta(seconds=1),
            order_id="manual-dup",
            filled_quantity=Decimal("0.4"),
            trade_id="trade-dup",
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")
        assert len(runtime.events) == events_before

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_duplicate_trade_id_without_cumulative_is_ignored(self, kind: str) -> None:
        """无累计量时按 trade_id 去重，同笔成交不重复扣。"""
        runtime = _owned_runtime(kind)
        ts = BASE + timedelta(minutes=5)
        assert runtime.apply_external_close_fill(
            "rb", Decimal("0.4"), ts=ts, order_id="manual-tid", trade_id="trade-tid"
        )
        assert not runtime.apply_external_close_fill(
            "rb",
            Decimal("0.4"),
            ts=ts + timedelta(seconds=1),
            order_id="manual-tid",
            trade_id="trade-tid",
        )
        assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")

    @pytest.mark.parametrize("kind", ["ir", "code"])
    def test_close_without_ownership_is_ignored(self, kind: str) -> None:
        runtime = _owned_runtime(kind)
        assert runtime.apply_external_close_fill(
            "rb", Decimal("1"), ts=BASE + timedelta(minutes=5), order_id="manual-3"
        )
        # 归属已清空；再来一笔外部平仓不得制造负仓/重复事件。
        events_before = len(runtime.events)
        changed = runtime.apply_external_close_fill(
            "rb", Decimal("1"), ts=BASE + timedelta(minutes=6), order_id="manual-4"
        )
        assert changed is False
        assert not any(event.event_type == "OWNERSHIP_RELEASED" for event in runtime.events[events_before:])
        assert runtime.ownership_view == {}
