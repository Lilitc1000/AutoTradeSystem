"""CTP 网关：报单/回报/撤单与成交投影。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from futures_trading.trading.domain.model.order import OrderStatus
from futures_trading.trading.infrastructure.ctp import adapters as A
from futures_trading.trading.infrastructure.ctp import worker as W

from ._ctp_adapters_support import (
    FakeBus,
    FakeField,
    _command,
    _fake_worker,
    _install_fake_mp,
    _reset_fake_worker,
    _start_trade_gateway,
)
from ._ctp_adapters_support import (
    _fake_ctp as _fake_ctp,
)

# ---- Fake CTP 模块 ----


class TestCtpTradeGateway:
    async def test_start_spawns_td_worker_and_waits_ready(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """交易侧：起 td worker 子进程（认证链在 worker 内），等 READY 置位。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        assert _fake_worker.calls, "应启动交易 worker"
        _contracts, _lifetime, mode, has_query = _fake_worker.calls[0]
        assert has_query, "交易 worker 必须带独立查询响应队列"
        assert mode == "td"
        assert gw._ready.is_set()
        assert gw._front_id == 1 and gw._session_id == 2  # 撤单定位
        await gw.stop()

    async def test_submit_sends_cmd_to_worker_and_returns_pending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """发单：指令经队列下发 worker（CTP 调用不在父进程）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        gw = A.CtpTradeGateway(A.CtpConfig(), bus)
        await gw.start()
        order = gw.submit(_command())
        assert order.status is OrderStatus.PENDING
        # worker 侧轮询收指令，等它被 Fake worker 取走
        import asyncio

        for _ in range(50):
            if _fake_worker.commands:
                break
            await asyncio.sleep(0.02)
        inserts = [c for c in _fake_worker.commands if c.get("action") == "submit"]
        assert len(inserts) == 1
        values = inserts[0]["values"]
        assert values["BrokerID"] == "9999"
        assert values["InstrumentID"] == "rb2601"
        assert values["OrderPriceType"] == "2"  # 限价（编码反直觉）
        assert gw.query(order.order_id) is order
        await gw.stop()

    async def test_submit_sets_exchange_id_from_instrument(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        import asyncio
        from decimal import Decimal

        from futures_trading.common.instrument import Exchange, Instrument

        gw = A.CtpTradeGateway(
            A.CtpConfig(),
            FakeBus(),
            {
                "rb": Instrument(
                    symbol="rb",
                    contract="rb2701",
                    name="rb",
                    exchange=Exchange.SHFE,
                    multiplier=Decimal("10"),
                    tick_size=Decimal("1"),
                    margin_rate=Decimal("0.1"),
                )
            },
        )
        await gw.start()
        gw.submit(_command())
        for _ in range(50):
            if _fake_worker.commands:
                break
            await asyncio.sleep(0.02)
        values = [c for c in _fake_worker.commands if c.get("action") == "submit"][0]["values"]
        assert values["ExchangeID"] == "SHFE"
        await gw.stop()

    async def test_rtn_trade_fills_order_and_publishes_fill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        gw = A.CtpTradeGateway(A.CtpConfig(), bus)
        await gw.start()
        order = gw.submit(_command())
        trade = FakeField()
        trade.OrderRef = gw._order_refs[order.order_id]
        trade.Volume = 2
        trade.Price = 3456.5
        trade.InstrumentID = "rb2601"
        # 柜台回报：先 SUBMITTED
        ack = FakeField()
        ack.OrderRef = gw._order_refs[order.order_id]
        ack.OrderStatus = "2"
        ack.OrderSubmitStatus = "0"
        ack.StatusMsg = ""
        gw._on_order(  # 父进程侧回报处理（worker 上报）
            {"OrderRef": ack.OrderRef, "OrderStatus": "2", "OrderSubmitStatus": "0", "StatusMsg": ""}
        )
        assert order.status is OrderStatus.SUBMITTED
        await gw._on_trade(
            {
                "OrderRef": trade.OrderRef,
                "InstrumentID": "rb2601",
                "Volume": "2",
                "Price": "3456.5",
                "TradeID": "T-1",
            }
        )
        assert order.status is OrderStatus.FILLED
        assert Decimal(order.avg_fill_price) == Decimal("3456.5")
        import asyncio

        for _ in range(50):
            if bus.fills:
                break
            await asyncio.sleep(0.02)
        assert bus.fills and bus.fills[0]["order_id"] == order.order_id
        # R-23.4：payload 必须带品种/合约/开平/方向/本笔量，策略侧才能在
        # 未登记 order_id 时识别手动/外部平仓并释放归属。
        fill = bus.fills[0]
        assert fill["symbol"] == "rb"
        assert fill["contract"] == "rb2601"
        assert fill["offset"] == "OPEN"
        assert fill["direction"] == "LONG"
        assert Decimal(fill["quantity"]) == Decimal("2")
        assert fill["trade_id"] == "T-1"
        await gw.stop()

    async def test_pending_order_promoted_to_submitted_by_status_3_5_without_cancel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PENDING + OnRtnOrder 3/3（已接受）→ SUBMITTED；3/5 绝不置 CANCELLED。

        旧实现 3/5 无条件 return，柜台已接受后本地仍 PENDING，周期对账报
        ``本地=PENDING 柜台=SUBMITTED`` 并阻断报单。
        """
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), bus, record_sink=records.append)
        await gw.start()
        order = gw.submit(_command())
        ref = gw._order_refs[order.order_id]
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
        # 5/3 是同一过渡回报的另一形态：仍是 SUBMITTED，不是 CANCELLED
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
        assert order.status is OrderStatus.SUBMITTED
        assert all(record["status"] != "CANCELLED" for record in records)
        # 对账：本地状态按三件套比较应与柜台一致（无 diff）
        from futures_trading.trading.application.execution.reconciliation import (
            BrokerOrder,
            compare_orders,
        )

        assert (
            compare_orders(
                [
                    {
                        "order_id": order.order_id,
                        "contract": order.contract,
                        "status": str(order.status),
                        "quantity": str(order.quantity),
                        "filled_quantity": str(order.filled_quantity),
                        "order_ref": ref,
                        "front_id": 1,
                        "session_id": 2,
                    }
                ],
                [
                    BrokerOrder(
                        order_ref=ref,
                        contract=order.contract,
                        status="SUBMITTED",
                        quantity=Decimal("2"),
                        filled_quantity=Decimal("0"),
                        front_id=1,
                        session_id=2,
                    )
                ],
            )
            == ()
        )
        await gw._on_trade(
            {
                "OrderRef": ref,
                "InstrumentID": "rb2601",
                "Volume": "2",
                "Price": "3456.5",
                "TradeID": "T1",
                "TradeDate": "20261104",
                "TradeTime": "10:00:00",
                "Direction": "0",
                "OffsetFlag": "0",
            }
        )
        assert order.status is OrderStatus.FILLED
        assert records[-1]["status"] == "FILLED"
        await gw.stop()

    async def test_submit_emits_pending_order_record_with_three_tuple(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """提交即写订单投影（PENDING/filled=0，三件套可查）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 11, "session_id": 22}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        order = gw.submit(_command())
        assert len(records) == 1
        record = records[0]
        assert record["order_id"] == order.order_id
        assert record["status"] == "PENDING"
        assert record["filled_quantity"] == "0"
        assert record["order_ref"] == gw._order_refs[order.order_id]
        assert (record["front_id"], record["session_id"]) == (11, 22)
        await gw.stop()

    async def test_order_record_carries_broker_times(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """OnRtnOrder 的 InsertTime/TradingDay 原样进入订单投影。"""
        gw, records, _order, ref = await _start_trade_gateway(monkeypatch)
        gw._on_order(
            {
                "OrderRef": ref,
                "FrontID": 1,
                "SessionID": 2,
                "OrderStatus": "2",
                "OrderSubmitStatus": "0",
                "StatusMsg": "",
                "InsertTime": "09:01:02",
                "TradingDay": "20261114",
            }
        )
        assert records[-1]["broker_insert_time"] == "09:01:02"
        assert records[-1]["broker_trading_day"] == "20261114"
        # 成交回报没有 InsertTime：只带 TradingDay 时不得清空已有报单时间，
        # 落库侧的“只补齐不覆盖”由 order_projection 保证（此处仅断言值原样透传）。
        await gw.stop()

    async def test_rtn_order_sequence_and_reject_projection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """2 → SUBMITTED，成交 1 手 → PARTIAL，3/5 不回退，再成交 → FILLED；拒单带原因。"""
        gw, records, order, ref = await _start_trade_gateway(monkeypatch)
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
        assert order.status is OrderStatus.SUBMITTED
        await gw._on_trade(
            {
                "OrderRef": ref,
                "InstrumentID": "rb2601",
                "Volume": "1",
                "Price": "3456.5",
                "TradeID": "T1",
                "TradeDate": "20261104",
                "TradeTime": "10:00:00",
                "Direction": "0",
                "OffsetFlag": "0",
            }
        )
        assert order.status is OrderStatus.PARTIAL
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
        assert order.status is OrderStatus.PARTIAL
        await gw._on_trade(
            {
                "OrderRef": ref,
                "InstrumentID": "rb2601",
                "Volume": "1",
                "Price": "3457.5",
                "TradeID": "T2",
                "TradeDate": "20261104",
                "TradeTime": "10:00:01",
                "Direction": "0",
                "OffsetFlag": "0",
            }
        )
        assert order.status is OrderStatus.FILLED
        assert [record["status"] for record in records] == [
            "PENDING",
            "SUBMITTED",
            "PARTIAL",
            "PARTIAL",
            "PARTIAL",
            "FILLED",
        ]  # 3/5 过渡不产生 CANCELLED

        rejected = gw.submit(_command())
        rejected_ref = gw._order_refs[rejected.order_id]
        gw._on_order(
            {
                "OrderRef": rejected_ref,
                "FrontID": 1,
                "SessionID": 2,
                "OrderStatus": "2",
                "OrderSubmitStatus": "4",
                "StatusMsg": "持仓不足",
            }
        )
        assert rejected.status is OrderStatus.REJECTED
        assert records[-1]["status"] == "REJECTED"
        assert records[-1]["reject_reason"] == "持仓不足"
        await gw.stop()

    async def test_rtn_order_reject_without_status_msg_gets_fallback_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """OnRtnOrder 拒单 StatusMsg 为空时不得落空原因。"""
        gw, records, order, ref = await _start_trade_gateway(monkeypatch)
        try:
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": "2",
                    "OrderSubmitStatus": "4",
                    "StatusMsg": "",
                }
            )
            assert order.status is OrderStatus.REJECTED
            reason = str(records[-1]["reject_reason"])
            assert "柜台未提供原因" in reason
            assert "OrderStatus=2" in reason
            assert "OrderSubmitStatus=4" in reason
        finally:
            await gw.stop()

    async def test_order_error_upgrades_empty_reject_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """先到空 StatusMsg 拒单，真实错误回报必须补齐原因。"""
        gw, records, order, ref = await _start_trade_gateway(monkeypatch)
        try:
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": "2",
                    "OrderSubmitStatus": "4",
                    "StatusMsg": "",
                }
            )
            assert "柜台未提供原因" in str(records[-1]["reject_reason"])
            await gw._handle_report(
                {
                    "type": W.ORDER_ERROR,
                    "source": "OnRspOrderInsert",
                    "error_id": 31,
                    "error_msg": "资金不足",
                    "data": {"OrderRef": ref, "FrontID": 1, "SessionID": 2},
                }
            )
            assert order.status is OrderStatus.REJECTED
            assert "资金不足" in str(order.reject_reason)
            assert order.reject_reason == records[-1]["reject_reason"]
            assert "柜台未提供原因" not in str(records[-1]["reject_reason"])
        finally:
            await gw.stop()

    async def test_order_error_without_error_msg_still_non_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ErrorID 有值但 ErrorMsg 为空时也要可读。"""
        gw, records, order, ref = await _start_trade_gateway(monkeypatch)
        try:
            await gw._handle_report(
                {
                    "type": W.ORDER_ERROR,
                    "source": "OnErrRtnOrderInsert",
                    "error_id": 42,
                    "error_msg": "",
                    "data": {"OrderRef": ref, "FrontID": 1, "SessionID": 2},
                }
            )
            reason = str(records[-1]["reject_reason"])
            assert order.status is OrderStatus.REJECTED
            assert "42" in reason
            assert "未提供错误信息" in reason
            assert reason.rstrip().endswith("）")
        finally:
            await gw.stop()

    async def test_snapshot_reject_uses_status_msg_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """柜台快照拒单同样用 StatusMsg，而不是固定文案。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        try:
            order = gw.submit(_command())
            gw._apply_status(
                order,
                OrderStatus.REJECTED,
                {"OrderStatus": "2", "OrderSubmitStatus": "4", "StatusMsg": "持仓不足"},
            )
            assert order.status is OrderStatus.REJECTED
            assert order.reject_reason == "持仓不足"
        finally:
            await gw.stop()

    async def test_late_reject_status_does_not_pollute_filled_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """已 FILLED 的订单收到迟到拒单状态不得写入 reject_reason。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]
            await gw._on_trade(
                {
                    "OrderRef": ref,
                    "InstrumentID": "rb2601",
                    "Volume": "2",
                    "Price": "3456.5",
                    "TradeID": "T1",
                    "TradeDate": "20261104",
                    "TradeTime": "10:00:00",
                    "Direction": "0",
                    "OffsetFlag": "0",
                }
            )
            assert order.status is OrderStatus.FILLED
            gw._on_order(
                {
                    "OrderRef": ref,
                    "FrontID": 1,
                    "SessionID": 2,
                    "OrderStatus": "2",
                    "OrderSubmitStatus": "4",
                    "StatusMsg": "",
                }
            )
            assert order.status is OrderStatus.FILLED
            assert order.reject_reason is None
        finally:
            await gw.stop()

    async def test_cancel_returns_cancelled_for_status_4(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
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
        await gw.stop()

    async def test_cancel_uses_three_tuple_from_submit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """撤单必须带提交会话的 FrontID+SessionID+OrderRef，禁止尾号兜底。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 11, "session_id": 22}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        order = gw.submit(_command())
        _fake_worker.commands.clear()
        gw.cancel(order.order_id)
        for _ in range(50):
            if _fake_worker.commands:
                break
            import asyncio

            await asyncio.sleep(0.02)
        cancel_cmds = [c for c in _fake_worker.commands if c.get("action") == "cancel"]
        assert len(cancel_cmds) == 1
        values = cancel_cmds[0]["values"]
        assert values["OrderRef"] == gw._order_refs[order.order_id]
        assert (values["FrontID"], values["SessionID"]) == (11, 22)
        await gw.stop()

    async def test_cancel_after_restore_uses_persisted_tuple_no_cross_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """两个 order_id 尾号相同但 OrderRef 不同：恢复后撤单不串单。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 11, "session_id": 22}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        rows = [
            {
                "order_id": "inst-Aabcdefghijkl",
                "order_ref": "101",
                "front_id": 7,
                "session_id": 8,
                "instance_id": "i1",
                "contract": "rb2601",
                "symbol": "rb",
                "direction": "LONG",
                "offset": "OPEN",
                "quantity": "1",
                "price_type": "LIMIT",
                "limit_price": "3000",
                "status": "SUBMITTED",
                "filled_quantity": "0",
            },
            {
                "order_id": "inst-Babcdefghijkl",
                "order_ref": "102",
                "front_id": 7,
                "session_id": 8,
                "instance_id": "i1",
                "contract": "rb2601",
                "symbol": "rb",
                "direction": "LONG",
                "offset": "OPEN",
                "quantity": "1",
                "price_type": "LIMIT",
                "limit_price": "3000",
                "status": "SUBMITTED",
                "filled_quantity": "0",
            },
        ]
        gw.restore_orders(rows)
        _fake_worker.commands.clear()
        gw.cancel("inst-Babcdefghijkl")
        for _ in range(50):
            if _fake_worker.commands:
                break
            import asyncio

            await asyncio.sleep(0.02)
        values = [c for c in _fake_worker.commands if c.get("action") == "cancel"][0]["values"]
        assert values["OrderRef"] == "102"
        assert (values["FrontID"], values["SessionID"]) == (7, 8)
        await gw.stop()

    async def test_cancel_without_order_ref_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        order = gw.submit(_command())
        gw._order_meta.pop(order.order_id)
        gw._order_refs.pop(order.order_id)
        with pytest.raises(RuntimeError, match="缺少 OrderRef"):
            gw.cancel(order.order_id)
        await gw.stop()

    async def test_order_ref_is_numeric_and_increasing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SimNow 要求同会话 OrderRef 为递增数字；哈希尾号会被判重复。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        from dataclasses import replace

        first = gw.submit(_command())
        second = gw.submit(replace(_command(), signal_id="s2"))
        r1 = int(gw._order_refs[first.order_id])
        r2 = int(gw._order_refs[second.order_id])
        assert str(r1).isdigit() and str(r2).isdigit()
        assert r2 > r1
        await gw.stop()

    async def test_submit_without_session_raises(self) -> None:
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        with pytest.raises(RuntimeError):
            gw.submit(_command())
