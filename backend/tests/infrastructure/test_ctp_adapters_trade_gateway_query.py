"""CTP 网关：执行轮次、迟到成交与错误回调。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_contract import PriceType
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.execution import ExecutionConfig, ExecutionService
from futures_trading.trading.application.execution import fill_writer as fill_writer_module
from futures_trading.trading.application.execution.fill_writer import FillWriter
from futures_trading.trading.domain.model.order import OrderStatus
from futures_trading.trading.infrastructure.ctp import adapters as A
from futures_trading.trading.infrastructure.ctp import worker as W

from ._ctp_adapters_support import (
    FakeBus,
    _command,
    _fake_worker,
    _install_fake_mp,
    _instrument,
    _reset_fake_worker,
    _start_trade_gateway,
)
from ._ctp_adapters_support import (
    _fake_ctp as _fake_ctp,
)

# ---- Fake CTP 模块 ----


class TestCtpTradeGateway:
    async def test_execution_rounds_have_distinct_ids_and_aggregate_fills(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同一 signal 多轮追单必须各有独立 order_id，执行器汇总全部成交。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        gw = A.CtpTradeGateway(A.CtpConfig(), bus)
        await gw.start()

        def tick(_contract: str, _account_id: int | None = None) -> Tick:
            return Tick(
                symbol="rb2601",
                ts=datetime.now(UTC),
                last_price=Price(Decimal("3456")),
                bid_price=Price(Decimal("3455")),
                ask_price=Price(Decimal("3457")),
            )

        service = ExecutionService(
            gw,
            tick,
            {"rb": _instrument()},
            ExecutionConfig(timeout_seconds=0.2, poll_interval=0.01, max_attempts=3),
        )
        # LIMIT 原价挂单不再追价，追单场景必须用 MARKET 语义。
        command = replace(
            _command(),
            quantity=Quantity(Decimal("3")),
            price_type=PriceType.MARKET,
        )
        task = asyncio.create_task(service.execute(command))

        async def wait_orders(count: int, timeout: float = 3.0) -> list[Any]:
            deadline = asyncio.get_running_loop().time() + timeout
            while asyncio.get_running_loop().time() < deadline:
                orders = list(gw._orders.values())
                if len(orders) >= count:
                    return orders
                await asyncio.sleep(0.01)
            raise AssertionError(f"等待 {count} 个订单超时")

        try:
            orders = await wait_orders(1)
            first = orders[0]
            await gw._on_trade(
                {
                    "OrderRef": gw._order_refs[first.order_id],
                    "InstrumentID": "rb2601",
                    "Volume": "1",
                    "Price": "3457",
                    "TradeID": "P0-2-T1",
                    "TradeDate": "20261104",
                    "TradeTime": "10:00:00",
                    "Direction": "0",
                    "OffsetFlag": "0",
                }
            )

            async def confirm_cancel_when_sent() -> None:
                """执行器撤单后等柜台终态；这里在收到 cancel 指令后回报撤单成功。"""
                for _ in range(300):
                    if any(c.get("action") == "cancel" for c in _fake_worker.commands):
                        gw._on_order(
                            {
                                "OrderRef": gw._order_refs[first.order_id],
                                "InstrumentID": "rb2601",
                                "OrderStatus": "4",
                                "OrderSubmitStatus": "1",
                                "StatusMsg": "",
                                "VolumeTotalOriginal": "3",
                                "VolumeTraded": "1",
                                "Direction": "0",
                                "CombOffsetFlag": "0",
                                "LimitPrice": "3457",
                                "FrontID": "1",
                                "SessionID": "2",
                            }
                        )
                        return
                    await asyncio.sleep(0.01)

            confirm_task = asyncio.create_task(confirm_cancel_when_sent())
            orders = await wait_orders(2)
            await confirm_task
            second = orders[1]
            assert first.order_id != second.order_id
            assert first.idempotency_key != second.idempotency_key
            assert first.quantity == Decimal("3")
            assert second.quantity == Decimal("2")  # 首轮已成交 1 手
            assert gw.query(first.order_id) is first  # 旧轮对象不被覆盖
            assert first.filled_quantity == Decimal("1")

            await gw._on_trade(
                {
                    "OrderRef": gw._order_refs[second.order_id],
                    "InstrumentID": "rb2601",
                    "Volume": "2",
                    "Price": "3457",
                    "TradeID": "P0-2-T2",
                    "TradeDate": "20261104",
                    "TradeTime": "10:00:01",
                    "Direction": "0",
                    "OffsetFlag": "0",
                }
            )
            result = await asyncio.wait_for(task, timeout=3.0)
            for _ in range(100):
                cancel_refs = [
                    str(command.get("values", {}).get("OrderRef"))
                    for command in _fake_worker.commands
                    if command.get("action") == "cancel"
                ]
                if gw._order_refs[first.order_id] in cancel_refs:
                    break
                await asyncio.sleep(0.01)
            assert gw._order_refs[first.order_id] in cancel_refs
        finally:
            if not task.done():
                task.cancel()
            await gw.stop()

        assert result.filled == Quantity(Decimal("3"))
        assert result.remaining == Quantity(Decimal("0"))
        assert result.completed is True
        assert result.attempts == 2
        assert first.filled_quantity + second.filled_quantity == Decimal("3")

    async def test_late_trade_after_cancel_publishes_and_persists(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """撤单回报先到、成交回报后到，成交仍须发布并正确落库。"""
        from futures_trading.trading.infrastructure.persistence import models

        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        # 账号隔离：成交落库要求 payload 带 account_id，使用显式账号配置。
        gw = A.CtpTradeGateway(A.CtpConfig(account_id=331), bus)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": "2",
                    "OrderSubmitStatus": "0",
                    "StatusMsg": "",
                }
            )
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": "4",
                    "OrderSubmitStatus": "1",
                    "StatusMsg": "",
                }
            )
            assert order.status is OrderStatus.CANCELLED

            await gw._on_trade(
                {  # 晚到的部分成交
                    "OrderRef": ref,
                    "InstrumentID": "rb2601",
                    "Volume": "1",
                    "Price": "3456.5",
                    "TradeID": "P1-6-T1",
                    "TradeDate": "20261104",
                    "TradeTime": "10:00:00",
                    "Direction": "0",
                    "OffsetFlag": "0",
                }
            )
            assert order.status is OrderStatus.CANCELLED  # 部分成交不伪造终态
            assert order.filled_quantity == Decimal("1")
            await gw._on_trade(
                {  # 剩余成交把终态纠正为 FILLED
                    "OrderRef": ref,
                    "InstrumentID": "rb2601",
                    "Volume": "1",
                    "Price": "3456.5",
                    "TradeID": "P1-6-T2",
                    "TradeDate": "20261104",
                    "TradeTime": "10:00:01",
                    "Direction": "0",
                    "OffsetFlag": "0",
                }
            )
            assert order.status is OrderStatus.FILLED
            assert len(bus.fills) == 2  # 两次成交都发布了，未被状态机吞掉
            assert all(fill["account_id"] == 331 for fill in bus.fills)
        finally:
            await gw.stop()

        monkeypatch.setattr(fill_writer_module, "database", db)
        # 先落账号 + 提交投影（委托量=2），成交只推进累计成交量。
        async with db.session() as session:
            if await session.get(models.TradeAccount, 331) is None:
                session.add(
                    models.TradeAccount(
                        id=331,
                        name="acct-331",
                        user_id="u331",
                        encrypted_password="x",
                        md_front="tcp://127.0.0.1:1",
                        trade_front="tcp://127.0.0.1:1",
                    )
                )
                await session.flush()
            session.add(
                models.Order(
                    order_id=order.order_id,
                    idempotency_key=f"ctp:{order.order_id}",
                    instance_id="i1",
                    account_id=331,
                    contract="rb2601",
                    symbol="rb",
                    direction="LONG",
                    offset="OPEN",
                    quantity=Decimal("2"),
                    price_type="LIMIT",
                    limit_price=Decimal("3456.5"),
                    status="SUBMITTED",
                    filled_quantity=Decimal("0"),
                )
            )
        writer = FillWriter()
        for fill in bus.fills:
            assert await writer.persist(fill) is True
        async with db.session() as session:
            trade_rows = (await session.execute(select(models.Trade))).scalars().all()
            order_row = (
                (await session.execute(select(models.Order).where(models.Order.order_id == order.order_id)))
                .scalars()
                .one()
            )
        assert [row.quantity for row in trade_rows] == [Decimal("1"), Decimal("1")]
        assert order_row.filled_quantity == Decimal("2")
        assert order_row.status == "FILLED"

    async def test_order_insert_error_marks_rejected_projection(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """OnRspOrderInsert/OnErrRtnOrderInsert 错误必须落 REJECTED。

        B-009：柜台回调来源必须进日志，便于区分 OnRspOrderInsert /
        OnErrRtnOrderInsert / OnRspError，同时不污染 reject_reason。
        """
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]
            with caplog.at_level("WARNING", logger=A.__name__):
                await gw._handle_report(
                    {
                        "type": W.ORDER_ERROR,
                        "source": "OnRspOrderInsert",
                        "error_id": 31,
                        "error_msg": "资金不足",
                        "data": {"OrderRef": ref, "InstrumentID": "rb2601"},
                    }
                )
            assert order.status is OrderStatus.REJECTED
            assert records[-1]["status"] == "REJECTED"
            assert "资金不足" in str(records[-1]["reject_reason"])
            assert "source=OnRspOrderInsert" in "\n".join(record.getMessage() for record in caplog.records)
        finally:
            await gw.stop()

    async def test_action_error_26_does_not_pollute_reject_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ErrorID=26（已全成交/已撤销，不能再撤）不写 reject_reason。

        该结果不是拒单；订单状态保持 SUBMITTED，reject_reason 必须为空，
        否则前端展示与“REJECTED 才应有原因”语义被污染。
        """
        gw, records, order, ref = await _start_trade_gateway(monkeypatch)
        try:
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": "2",
                    "OrderSubmitStatus": "0",
                    "StatusMsg": "",
                }
            )
            await gw._handle_report(
                {
                    "type": W.ACTION_ERROR,
                    "source": "OnRspOrderAction",
                    "error_id": 26,
                    "error_msg": "CTP:报单已全成交或已撤销，不能再撤",
                    "data": {"OrderRef": ref, "FrontID": 1, "SessionID": 2},
                }
            )
            assert order.status is OrderStatus.SUBMITTED
            assert records[-1]["status"] == "SUBMITTED"
            assert records[-1]["reject_reason"] is None
        finally:
            await gw.stop()

    async def test_action_error_real_cancel_failure_records_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """对照：真正的撤单失败错误仍写 reject_reason（保证告警不丢）。"""
        gw, records, order, ref = await _start_trade_gateway(monkeypatch)
        try:
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": "2",
                    "OrderSubmitStatus": "0",
                    "StatusMsg": "",
                }
            )
            await gw._handle_report(
                {
                    "type": W.ACTION_ERROR,
                    "source": "OnRspOrderAction",
                    "error_id": 42,
                    "error_msg": "撤单被拒绝",
                    "data": {"OrderRef": ref, "FrontID": 1, "SessionID": 2},
                }
            )
            assert order.status is OrderStatus.SUBMITTED
            assert "撤单被拒绝" in str(records[-1]["reject_reason"])
        finally:
            await gw.stop()

    @pytest.mark.parametrize("source", ["OnRspOrderAction", "OnErrRtnOrderAction"])
    async def test_action_error_logs_callback_source(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        source: str,
    ) -> None:
        """B-009：ACTION_ERROR 的 source 必须进日志，区分两个撤单错误回调。

        source 只用于诊断，不改变状态机：真拒单仍写 reject_reason。
        """
        gw, records, order, ref = await _start_trade_gateway(monkeypatch)
        try:
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": "2",
                    "OrderSubmitStatus": "0",
                    "StatusMsg": "",
                }
            )
            with caplog.at_level("WARNING", logger=A.__name__):
                await gw._handle_report(
                    {
                        "type": W.ACTION_ERROR,
                        "source": source,
                        "error_id": 42,
                        "error_msg": "撤单被拒绝",
                        "data": {"OrderRef": ref, "FrontID": 1, "SessionID": 2},
                    }
                )
            messages = "\n".join(record.getMessage() for record in caplog.records)
            assert f"source={source}" in messages
            assert order.status is OrderStatus.SUBMITTED
            assert "撤单被拒绝" in str(records[-1]["reject_reason"])
        finally:
            await gw.stop()

    async def test_cancel_request_then_status_5_marks_cancelled_without_regression(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """cancel() 后收到 OrderStatus=5 → CANCELLED；后续 3/2 不得回退。

        现场：SimNow 7x24 探针撤单柜台 3→5，本地 521/465 长期 SUBMITTED。
        CTP 字段本身无法区分“未成交过渡”和“撤单完成”，用 pending_cancel
        标志把“本系统已发撤单请求”作为区分依据。
        """
        gw, records, order, ref = await _start_trade_gateway(monkeypatch)
        gw._on_order(
            {
                "OrderRef": ref,
                "FrontID": 1,
                "SessionID": 2,
                "OrderStatus": "3",
                "OrderSubmitStatus": "3",
                "StatusMsg": "",
            }
        )
        assert order.status is OrderStatus.SUBMITTED
        gw.cancel(order.order_id)
        assert order.order_id in gw._pending_cancel
        gw._on_order(
            {
                "OrderRef": ref,
                "FrontID": 1,
                "SessionID": 2,
                "OrderStatus": "5",
                "OrderSubmitStatus": "3",
                "StatusMsg": "",
            }
        )
        assert order.status is OrderStatus.CANCELLED
        assert records[-1]["status"] == "CANCELLED"
        assert order.order_id not in gw._pending_cancel
        # 终态不回退：迟到的过渡/挂单回报不得把 CANCELLED 改回 SUBMITTED
        for raw in ("3", "2", "5"):
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": raw,
                    "OrderSubmitStatus": "3",
                    "StatusMsg": "",
                }
            )
            assert order.status is OrderStatus.CANCELLED
        await gw.stop()
