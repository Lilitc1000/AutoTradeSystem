"""CTP 账户：查询通道隔离、会话 epoch 与 worker 重启。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.trading.infrastructure.ctp import adapters as A
from futures_trading.trading.infrastructure.ctp import worker as W

from ._ctp_adapters_support import (
    FakeBus,
    _AliveWorker,
    _command,
    _fake_worker,
    _install_fake_mp,
    _reset_fake_worker,
)
from ._ctp_adapters_support import (
    _fake_ctp as _fake_ctp,
)

# ---- Fake CTP 模块 ----


# ---- 查询独立通道 ----
class TestQueryChannelIsolation:
    async def test_position_query_survives_realtime_consumer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """实时消费协程取走 POSITION 后，独立查询仍返回柜台持仓；20/20 不丢。"""
        import asyncio

        _install_fake_mp(monkeypatch)
        _reset_fake_worker(
            [
                {"type": W.READY, "front_id": 1, "session_id": 2},
                # 预置一条 POSITION 到实时队列：旧实现会被 _consume 取走并丢弃
                {"type": W.POSITION, "data": {"InstrumentID": "rb2701", "Position": "9"}},
            ]
        )
        _fake_worker.query_reply_on_cmd = {
            "query_position": [
                {
                    "type": W.POSITION,
                    "data": {
                        "InstrumentID": "rb2701",
                        "PosiDirection": "2",
                        "Position": "3",
                        "TodayPosition": "3",
                        "YdPosition": "0",
                        "PositionProfit": "-120.5",
                    },
                },
                {"type": W.POSITION_DONE},
            ]
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        # 等消费协程取走实时队列里的 POSITION：必须被缓存而不是静默丢弃
        for _ in range(100):
            if gw._last_position_report is not None:
                break
            await asyncio.sleep(0.02)
        assert gw._last_position_report is not None
        for _ in range(20):
            rows = await asyncio.to_thread(gw.position_snapshot)
            assert [row["Position"] for row in rows] == ["3"]
            # §7.5：adapter 原样透传柜台逐持仓浮盈，供 API 标 BROKER。
            assert rows[0]["PositionProfit"] == "-120.5"
        await gw.stop()

    async def test_query_timeout_is_not_empty_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """查询未收到 DONE 必须超时失败，不能当“柜台无持仓”。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {"query_position": []}
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        with pytest.raises(TimeoutError):
            gw._query(W.POSITION, W.POSITION, W.POSITION_DONE, timeout=0.3)
        await gw.stop()

    def test_worker_uses_parent_request_id_for_query(self) -> None:
        """查询 request_id 由父进程指定（worker 从 values 读取），响应可关联。"""
        calls: list[int] = []

        class _Api:
            def ReqQryInvestorPosition(self, _field: Any, request_id: int) -> None:
                calls.append(request_id)

        W._CMD_STATE["req_id"] = 0
        W._handle_cmd(
            _Api(),
            {"action": "query_position", "values": {"request_id": 77}},
            None,
            None,
            None,
            object(),
            None,
            None,
        )
        assert calls == [77]

    async def test_balance_snapshot_returns_balance_not_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """equity 取 Balance（客户权益），Available 单独返回。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_account": [
                {
                    "type": W.ACCOUNT,
                    "data": {"Balance": "100000.00", "Available": "80000.00"},
                },
                {"type": W.ACCOUNT_DONE},
            ]
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        assert gw.balance_snapshot() == Decimal("100000.00")
        assert gw.available_snapshot() == Decimal("80000.00")
        assert gw.account_snapshot()["Balance"] == "100000.00"
        await gw.stop()

    async def test_query_error_raises_and_keeps_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """柜台查询 ErrorID!=0 必须抛错，不能当空快照覆盖。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_order": [
                {
                    "type": W.QUERY_ERROR,
                    "error_id": 7,
                    "error_msg": "查询权限不足",
                }
            ],
            "query_position": [
                {
                    "type": W.QUERY_ERROR,
                    "error_id": 8,
                    "error_msg": "持仓查询失败",
                }
            ],
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        with pytest.raises(RuntimeError, match="ErrorID=8"):
            gw.position_snapshot()
        assert gw._positions == []
        with pytest.raises(RuntimeError, match="query_order ErrorID=7"):
            await gw.reconciliation_snapshot()
        await gw.stop()

    async def test_reconciliation_snapshot_uses_query_queue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """对账四类查询都从独立队列取响应（不依赖实时消费者）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_order": [
                {"type": W.ORDER_SNAPSHOT, "data": {"OrderRef": "101", "InstrumentID": "rb2701"}},
                {"type": W.ORDER_SNAPSHOT_DONE},
            ],
            "query_trade": [
                {"type": W.TRADE_SNAPSHOT, "data": {"TradeID": "T1", "OrderRef": "101"}},
                {"type": W.TRADE_SNAPSHOT_DONE},
            ],
            "query_position": [
                {"type": W.POSITION, "data": {"InstrumentID": "rb2701", "Position": "1"}},
                {"type": W.POSITION_DONE},
            ],
            "query_account": [
                {"type": W.ACCOUNT, "data": {"TradingDay": "20261111", "Balance": "100000.00"}},
                {"type": W.ACCOUNT_DONE},
            ],
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        snapshot = await gw.reconciliation_snapshot()
        assert snapshot["orders"][0]["OrderRef"] == "101"
        assert snapshot["trades"][0]["TradeID"] == "T1"
        assert snapshot["positions"][0]["Position"] == "1"
        assert snapshot["trading_day"] == "20261111"
        await gw.stop()

    async def test_reconciliation_snapshot_logs_queries_with_counts(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """DEBUG 日志逐项证明查询发起/完成及数量（含柜台交易日）。

        发起/完成明细已从 INFO 降为 DEBUG（每 30s 每账号刷屏）；错误仍走
        ERROR/WARNING，由 _query 抛错后上层记录。
        """
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_order": [
                {"type": W.ORDER_SNAPSHOT, "data": {"OrderRef": "101", "InstrumentID": "rb2701"}},
                {"type": W.ORDER_SNAPSHOT_DONE},
            ],
            "query_trade": [
                {"type": W.TRADE_SNAPSHOT, "data": {"TradeID": "T1", "OrderRef": "101"}},
                {"type": W.TRADE_SNAPSHOT_DONE},
            ],
            "query_position": [
                {"type": W.POSITION, "data": {"InstrumentID": "rb2701", "Position": "1"}},
                {"type": W.POSITION_DONE},
            ],
            "query_account": [
                {"type": W.ACCOUNT, "data": {"TradingDay": "20261111", "Balance": "100000.00"}},
                {"type": W.ACCOUNT_DONE},
            ],
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        with caplog.at_level("DEBUG", logger=A.__name__):
            await gw.reconciliation_snapshot()
        text = "\n".join(record.getMessage() for record in caplog.records)
        for query in ("ReqQryOrder", "ReqQryTrade", "ReqQryInvestorPosition", "ReqQryTradingAccount"):
            assert f"柜台查询发起：{query}" in text
            assert f"柜台查询完成：{query}" in text
        assert "ReqQryOrder 返回 1 笔" in text
        assert "ReqQryTrade 返回 1 笔" in text
        assert "ReqQryInvestorPosition 返回 1 行" in text
        assert "TradingDay=20261111" in text
        await gw.stop()


# ---- 重启同步：会话代数 ----
class TestSessionEpoch:
    async def test_ready_after_restart_bumps_epoch_and_notifies(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        resets: list[int] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), on_session_reset=lambda: resets.append(gw.session_epoch))
        await gw.start()
        assert gw.session_epoch == 1  # 首次就绪
        assert resets == []  # 首次不触发“重启”同步

        await gw._handle_report({"type": W.READY, "front_id": 3, "session_id": 4})
        assert gw.session_epoch == 2
        assert resets == [2]  # 重启 READY 触发上层修复

        await gw._handle_report({"type": W.DISCONNECTED, "reason": 4097})
        assert gw.session_epoch == 3
        assert gw.ready is False
        with pytest.raises(RuntimeError, match="未就绪"):
            gw.submit(_command())
        await gw.stop()


class TestAuthFailureRecovery:
    async def test_auth_error_fail_closes_bumps_epoch_and_recovers_on_ready(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """认证/登录失败：清 ready + 推进 epoch；恢复 READY 后重新同步并 ready。"""
        resets: list[int] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), on_session_reset=lambda: resets.append(gw.session_epoch))
        gw._worker = _AliveWorker()
        gw._ready.set()
        gw.session_epoch = 1

        with caplog.at_level(logging.ERROR, logger=A.logger.name):
            await gw._handle_report(
                {
                    "type": W.AUTH_ERROR,
                    "source": "OnRspUserLogin",
                    "error_id": 8,
                    "error_msg": "CTP:登录失败",
                }
            )

        assert gw.ready is False
        assert gw.session_epoch == 2  # epoch 不能冻结
        assert resets == []
        assert "OnRspUserLogin" in caplog.text
        assert "error_id=8" in caplog.text
        with pytest.raises(RuntimeError, match="未就绪"):
            gw.submit(_command())

        # worker 重建后 READY：ready 恢复、epoch 继续增长、触发上层重新对账
        await gw._handle_report({"type": W.READY, "front_id": 5, "session_id": 6})
        assert gw.ready is True
        assert gw.session_epoch == 3
        assert resets == [3]
        assert gw._failure_streak == 0

    def test_restart_backoff_is_bounded(self) -> None:
        """连续失败按 0/2/4/…/60s 退避，避免窗口外重启风暴。"""
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        delays: list[float] = []
        for streak in range(1, 9):
            gw._failure_streak = streak
            delays.append(gw._restart_delay())

        assert delays == [0.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]

        # 长时间停服（失败次数很大）不得让 2**n 溢出，也不得无限等待
        gw._failure_streak = 10_000
        assert gw._restart_delay() == 60.0

    async def test_supervisor_defers_restart_during_backoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """worker 退出后按失败次数退避重建（本例第 5 次 → 16s 内不重建）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([])
        _fake_worker.exit_immediately = True
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        gw._failure_streak = 4
        gw._loop = asyncio.get_running_loop()
        gw._start_worker()
        gw._supervisor = asyncio.create_task(gw._supervise())
        try:
            await asyncio.sleep(2.5)
            assert gw._restart_count == 1
            assert gw._failure_streak == 5
            assert gw._restart_delay() == 16.0
            # 退避期内不重建：旧 worker 仍是已退出实例
            assert gw._worker is not None and not gw._worker.is_alive()
        finally:
            gw._stopping = True
            supervisor = gw._supervisor
            assert supervisor is not None
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor


# ---- P1：worker 重启队列残留 ----
class TestWorkerRestartQueues:
    async def test_restart_rebuilds_channels_and_discards_stale_submit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """worker 重启重建指令/查询队列：旧 submit 不会在新会话执行。"""
        import queue as _queue

        _install_fake_mp(monkeypatch)
        _reset_fake_worker([])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        old_cmd = _queue.Queue()
        old_query = _queue.Queue()
        gw._cmd_queue = old_cmd
        gw._query_queue = old_query
        gw._query_stale = [{"type": W.POSITION}]
        gw._ready.set()
        old_cmd.put({"action": "submit", "values": {"OrderRef": "stale"}})
        old_query.put({"type": W.POSITION, "request_id": 1, "data": {"InstrumentID": "rb2701"}})

        gw._restart_worker()
        try:
            assert gw._cmd_queue is not old_cmd
            assert gw._query_queue is not old_query
            assert gw._cmd_queue.empty()
            assert gw._query_queue.empty()
            assert gw._query_stale == []
            assert gw.ready is False  # 新 worker 未 READY 前 fail-closed
        finally:
            await gw.stop()

    async def test_query_bound_to_old_queue_times_out_after_restart(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """旧查询绑定重启前队列：不会读到新会话响应，必须明确超时。"""
        import queue as _queue
        import threading

        class _AliveWorker:
            exitcode = 0

            def is_alive(self) -> bool:
                return True

        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        gw._worker = _AliveWorker()
        gw._ready.set()
        old_query = _queue.Queue()
        gw._cmd_queue = _queue.Queue()
        gw._query_queue = old_query
        errors: list[BaseException] = []

        def _run() -> None:
            try:
                gw._query(W.POSITION, W.POSITION, W.POSITION_DONE, timeout=0.5)
            except BaseException as exc:  # noqa: BLE001 - 测试线程收集回调与断言异常，避免线程静默终止
                errors.append(exc)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        # 模拟 worker 重启：父进程换新查询队列，并把“看起来匹配”的新响应
        # 放进新队列；旧查询若读新队列会串响应，正确实现应继续等旧队列。
        new_query = _queue.Queue()
        gw._query_queue = new_query
        new_query.put({"type": W.POSITION, "request_id": 1, "data": {"InstrumentID": "wrong"}})
        new_query.put({"type": W.POSITION_DONE, "request_id": 1})
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], TimeoutError)


def test_order_snapshot_fields_include_insert_time_and_trading_day() -> None:
    """订单快照必须带 InsertTime/TradingDay，否则业务键时间校验恒真。"""
    assert "InsertTime" in W._ORDER_FIELDS
    assert "TradingDay" in W._ORDER_FIELDS
