"""CTP 适配器测试（Fake openctp 模块，验证回调链与聚合链路，不需真连）。

覆盖：
- 行情：订阅（bytes list）、tick → 总线/账号级快照；**绝不发布 md.bar**（
  bar 唯一源 tq_stream，CTP/TQ 不混源）
- 报单：认证→登录链、submit → ReqOrderInsert、OnRtnTrade → 成交 + fill 发布
- 账户：CtpAccount 代理 gateway 的资金/持仓快照
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.instrument import Instrument
from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.execution import ExecutionConfig, ExecutionService
from futures_trading.trading.application.execution import fill_writer as fill_writer_module
from futures_trading.trading.application.execution.fill_writer import FillWriter
from futures_trading.trading.domain.model.order import OrderStatus
from futures_trading.trading.infrastructure.ctp import adapters as A
from futures_trading.trading.infrastructure.ctp import worker as W

# ---- Fake CTP 模块 ----


class FakeField:
    """CTP 字段对象替身（setattr 任意属性）。"""


class FakeRspInfo:
    def __init__(self, error_id: int = 0, msg: str = "") -> None:
        self.ErrorID = error_id
        self.ErrorMsg = msg


class FakeLoginResp:
    TradingDay = "20260101"
    FrontID = 1
    SessionID = 1


class FakeBus:
    def __init__(self) -> None:
        self.bars: list[dict[str, Any]] = []
        self.fills: list[dict[str, Any]] = []
        self.ticks: list[dict[str, Any]] = []
        self.snapshots: list[tuple[str, dict[str, Any]]] = []
        self.ctp_snapshots: list[tuple[int, str, dict[str, Any]]] = []

    async def publish_bar(self, payload: dict[str, Any]) -> None:
        self.bars.append(payload)

    async def publish_tick(self, payload: dict[str, Any]) -> None:
        self.ticks.append(payload)

    async def save_quote_snapshot(self, symbol: str, payload: dict[str, Any]) -> None:
        self.snapshots.append((symbol, payload))

    async def save_ctp_quote_snapshot(
        self, account_id: int, contract: str, payload: dict[str, Any]
    ) -> None:
        self.ctp_snapshots.append((account_id, contract, payload))

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        if channel == "trade.fill":
            self.fills.append(payload)


class FakeMdApi:
    instances: list[FakeMdApi] = []

    def __init__(self, flow_path: str) -> None:
        self.flow_path = flow_path
        self.calls: list[tuple[str, Any]] = []
        self.spi: Any = None
        FakeMdApi.instances.append(self)

    @classmethod
    def CreateFtdcMdApi(cls, flow_path: str) -> FakeMdApi:
        return cls(flow_path)

    def RegisterSpi(self, spi: Any) -> None:
        self.spi = spi
        self.calls.append(("RegisterSpi", spi))

    def RegisterFront(self, addr: str) -> None:
        self.calls.append(("RegisterFront", addr))

    def Init(self) -> None:
        self.calls.append(("Init", None))
        if self.spi is not None:
            self.spi.OnFrontConnected()

    def ReqUserLogin(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqUserLogin", field))
        if self.spi is not None:
            self.spi.OnRspUserLogin(FakeLoginResp(), FakeRspInfo(0), request_id, True)

    def SubscribeMarketData(self, codes: list[bytes], count: int) -> None:
        self.calls.append(("SubscribeMarketData", (codes, count)))

    def Release(self) -> None:
        self.calls.append(("Release", None))


class FakeMdSpi:
    """spi 基类替身（适配器内部继承它）。"""


class FakeTdApi:
    instances: list[FakeTdApi] = []

    def __init__(self, flow_path: str) -> None:
        self.flow_path = flow_path
        self.calls: list[tuple[str, Any]] = []
        self.spi: Any = None
        FakeTdApi.instances.append(self)

    @classmethod
    def CreateFtdcTraderApi(cls, flow_path: str) -> FakeTdApi:
        return cls(flow_path)

    def RegisterSpi(self, spi: Any) -> None:
        self.spi = spi

    def RegisterFront(self, addr: str) -> None:
        self.calls.append(("RegisterFront", addr))

    def SubscribePrivateTopic(self, topic: int) -> None:
        return

    def SubscribePublicTopic(self, topic: int) -> None:
        return

    def Init(self) -> None:
        self.calls.append(("Init", None))
        if self.spi is not None:
            self.spi.OnFrontConnected()

    def ReqAuthenticate(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqAuthenticate", field))
        if self.spi is not None:
            self.spi.OnRspAuthenticate(FakeField(), FakeRspInfo(0), request_id, True)

    def ReqSettlementInfoConfirm(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqSettlementInfoConfirm", field))
        if self.spi is not None:
            self.spi.OnRspSettlementInfoConfirm(FakeField(), FakeRspInfo(0), request_id, True)

    def ReqUserLogin(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqUserLogin", field))
        if self.spi is not None:
            self.spi.OnRspUserLogin(FakeLoginResp(), FakeRspInfo(0), request_id, True)

    def ReqOrderInsert(self, field: Any, request_id: int) -> None:
        # 只记录发单；柜台回报由测试显式触发（保持 PENDING 语义可断言）
        self.calls.append(("ReqOrderInsert", field))

    def ReqOrderAction(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqOrderAction", field))

    def ReqQryTradingAccount(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqQryTradingAccount", field))
        account = FakeField()
        account.Available = "123456.78"
        if self.spi is not None:
            self.spi.OnRspQryTradingAccount(account, FakeRspInfo(0), request_id, True)

    def ReqQryInvestorPosition(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqQryInvestorPosition", field))
        if self.spi is not None:
            self.spi.OnRspQryInvestorPosition(None, FakeRspInfo(0), request_id, True)

    def Release(self) -> None:
        self.calls.append(("Release", None))


class FakeTdSpi:
    pass


class FakeMdModule:
    CThostFtdcMdApi = FakeMdApi
    CThostFtdcMdSpi = FakeMdSpi
    CThostFtdcReqUserLoginField = FakeField


class FakeTdModule:
    CThostFtdcTraderApi = FakeTdApi
    CThostFtdcTraderSpi = FakeTdSpi
    CThostFtdcReqAuthenticateField = FakeField
    CThostFtdcReqUserLoginField = FakeField
    CThostFtdcSettlementInfoConfirmField = FakeField
    CThostFtdcInputOrderField = FakeField
    CThostFtdcInputOrderActionField = FakeField
    CThostFtdcQryTradingAccountField = FakeField
    CThostFtdcQryInvestorPositionField = FakeField
    CThostFtdcQryOrderField = FakeField


@pytest.fixture(autouse=True)
def _fake_ctp(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeMdApi.instances.clear()
    FakeTdApi.instances.clear()
    monkeypatch.setattr(A, "_load_ctp", lambda: (FakeMdModule, FakeTdModule))


def _instrument(symbol: str = "rb") -> Instrument:
    return Instrument(
        symbol=symbol,
        contract=f"{symbol}2601",
        name="螺纹钢",
        exchange="SHFE",
        multiplier=Decimal("10"),
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.1"),
    )


def _command() -> OrderCommand:
    return OrderCommand(
        instance_id="i1",
        contract="rb2601",
        symbol="rb",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Quantity(Decimal("2")),
        price_type=PriceType.LIMIT,
        limit_price=Price(Decimal("3456.5")),
        signal_id="s1",
    )


# ---- CTP worker 子进程测试替身（崩溃隔离架构）----


class _FakeProcess:
    """用线程模拟 multiprocessing.Process（测试内不起真子进程）。"""

    def __init__(
        self,
        target: Any = None,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        name: str = "",
        daemon: bool = True,
    ) -> None:
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.pid = 12345
        self.exitcode: int | None = 0
        self._thread: Any = None

    def start(self) -> None:
        import threading as _threading

        self._thread = _threading.Thread(
            target=self.target, args=self.args, kwargs=self.kwargs, daemon=True
        )
        self._thread.start()

    def is_alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def terminate(self) -> None:
        self.exitcode = -15

    def join(self, timeout: float | None = None) -> None:
        return


class _FakeCtx:
    def Queue(self) -> Any:
        import queue as _queue

        return _queue.Queue()

    def Process(self, **kwargs: Any) -> _FakeProcess:
        return _FakeProcess(**kwargs)


def _install_fake_mp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(A.multiprocessing, "get_context", lambda _name: _FakeCtx())


def _fake_worker(  # noqa: PLR0913 - 对齐真 worker 签名
    q: Any,
    cmd_q: Any,
    config: Any,
    contracts: list[str],
    lifetime: float | None = None,
    mode: str = "md",
    query_q: Any = None,
) -> None:
    """Fake CTP worker：塞预设回报 + 记录父进程下发的指令。

    query_q：查询响应独立队列；与真实 worker 一样，查询响应
    只写这里，实时回报只写 q。
    """
    _fake_worker.calls.append((list(contracts), lifetime, mode, query_q is not None))  # type: ignore[attr-defined]
    for item in _fake_worker.queue_put:  # type: ignore[attr-defined]
        q.put(item)
    if _fake_worker.exit_immediately:  # type: ignore[attr-defined]
        return  # 模拟崩溃
    import queue as _q
    import time as _time

    deadline = _time.time() + 30
    while _time.time() < deadline:
        if cmd_q is None:
            _time.sleep(0.05)  # md 模式无指令队列
            continue
        try:
            cmd = cmd_q.get_nowait()
        except _q.Empty:
            _time.sleep(0.02)
            continue
        _fake_worker.commands.append(cmd)  # type: ignore[attr-defined]
        # 按需触发预设回报（submit → 委托/成交回报）
        for item in _fake_worker.reply_on_cmd:  # type: ignore[attr-defined]
            q.put(item)
        # 查询响应：与真实 worker 一致只走 query_q，并回填 request_id
        # （真实 worker 从 values["request_id"] 取，见 worker._handle_cmd）
        replies = _fake_worker.query_reply_on_cmd.get(cmd.get("action"))  # type: ignore[attr-defined]
        if replies:
            values = cmd.get("values") or {}
            request_id = values.get("request_id") or cmd.get("request_id")
            target = query_q if query_q is not None else q
            for item in replies:
                target.put({**item, "request_id": request_id})


_fake_worker.calls = []  # type: ignore[attr-defined]
_fake_worker.queue_put = []  # type: ignore[attr-defined]
_fake_worker.commands = []  # type: ignore[attr-defined]
_fake_worker.reply_on_cmd = []  # type: ignore[attr-defined]
_fake_worker.query_reply_on_cmd = {}  # type: ignore[attr-defined]
_fake_worker.exit_immediately = False  # type: ignore[attr-defined]


def _reset_fake_worker(queue_put: list[dict[str, Any]]) -> None:
    """重置 Fake worker 状态（每个用例前调用）。"""
    _fake_worker.calls.clear()  # type: ignore[attr-defined]
    _fake_worker.commands.clear()  # type: ignore[attr-defined]
    _fake_worker.reply_on_cmd = []  # type: ignore[attr-defined]
    _fake_worker.query_reply_on_cmd = {}  # type: ignore[attr-defined]
    _fake_worker.queue_put = queue_put  # type: ignore[attr-defined]
    _fake_worker.exit_immediately = False  # type: ignore[attr-defined]


def _depth_dict(symbol: str, time_str: str, last: str) -> dict[str, Any]:
    """worker 上报的 tick 字典（等价于 _field_to_dict(行情字段)）。"""
    return {
        "InstrumentID": symbol,
        "UpdateTime": time_str,
        "UpdateMillisec": 0,
        "LastPrice": last,
        "Volume": 10,
        "OpenInterest": 100,
        "BidPrice1": last,
        "AskPrice1": last,
    }


def _depth(symbol: str, time_str: str, last: str) -> Any:
    field = FakeField()
    field.InstrumentID = symbol
    field.UpdateTime = time_str
    field.UpdateMillisec = 0
    field.LastPrice = last
    field.Volume = 10
    field.OpenInterest = 100
    field.BidPrice1 = last
    field.AskPrice1 = last
    return field


# ---- 行情 ----


class TestCtpMarketData:
    async def test_unsubscribe_result_error_id_zero_is_success(self) -> None:
        """C5 回归：退订回执 error_id=0（CTP:No Error）必须判成功。

        旧实现把 ``ok`` 写死为 ``kind == SUBSCRIBE_RESULT``，成功退订被判失败 →
        mark_unsubscribe_failed → 每轮重试并把已清理合约写回 subscribed。
        """
        md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {})
        seen: list[tuple[str, str, bool, int, str]] = []

        async def listener(
            contract: str, action: str, ok: bool, error_id: int, error_msg: str
        ) -> None:
            seen.append((contract, action, ok, error_id, error_msg))

        md.set_listeners(subscription=listener)
        await md._on_subscription_result(  # noqa: SLF001 - 被测回执分发
            A.UNSUBSCRIBE_RESULT,
            {"contract": "ag2702", "error_id": 0, "error_msg": "CTP:No Error"},
        )
        await md._on_subscription_result(  # noqa: SLF001
            A.UNSUBSCRIBE_RESULT,
            {"contract": "ag2702", "error_id": 31, "error_msg": "not subscribed"},
        )

        assert seen == [
            ("ag2702", "unsubscribe", True, 0, "CTP:No Error"),
            ("ag2702", "unsubscribe", False, 31, "not subscribed"),
        ]

    async def test_subscribe_result_error_id_zero_is_dispatched_and_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F-80-C：成功订阅回执必须分发为 ok=True，并留 INFO 可观测日志。"""
        md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {})
        seen: list[tuple[str, str, bool, int, str]] = []

        async def listener(
            contract: str, action: str, ok: bool, error_id: int, error_msg: str
        ) -> None:
            seen.append((contract, action, ok, error_id, error_msg))

        md.set_listeners(subscription=listener)
        with caplog.at_level(logging.INFO, logger=A.logger.name):
            await md._on_subscription_result(  # noqa: SLF001 - 被测回执分发
                A.SUBSCRIBE_RESULT,
                {"contract": "ag2702", "error_id": 0, "error_msg": "CTP:No Error"},
            )

        assert seen == [("ag2702", "subscribe", True, 0, "CTP:No Error")]
        assert any(
            record.levelno == logging.INFO
            and "subscribe" in record.getMessage()
            and "ag2702" in record.getMessage()
            and "error_id=0" in record.getMessage()
            for record in caplog.records
        )

    async def test_subscribe_before_start_only_records(self) -> None:
        md = A.CtpMarketData(A.CtpConfig(), FakeBus(), {"rb": _instrument()})
        md.subscribe(["rb"])
        assert md._subscribed == ["rb"]  # noqa: SLF001

    async def test_start_spawns_worker_with_contracts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """父侧契约：启动 worker 子进程并传入订阅合约列表。"""
        _install_fake_mp(monkeypatch)
        _fake_worker.calls.clear()
        _fake_worker.queue_put = [{"type": A.READY, "trading_day": "20260101"}]
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        md = A.CtpMarketData(A.CtpConfig(), FakeBus(), {"rb": _instrument()})
        md.subscribe(["rb"])
        await md.start()
        assert _fake_worker.calls, "应启动 CTP worker"
        contracts, _lifetime, _mode, _has_query = _fake_worker.calls[0]
        assert contracts == ["rb"]
        assert _mode == "md"
        assert md._ready.is_set()  # noqa: SLF001  # READY 消息后置位
        await md.stop()

    async def test_worker_exit_triggers_restart(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """崩溃隔离核心：worker 退出 → 父进程自动重启（计数递增）。"""
        _install_fake_mp(monkeypatch)
        _fake_worker.calls.clear()
        _fake_worker.queue_put = [{"type": A.READY, "trading_day": "20260101"}]
        _fake_worker.exit_immediately = True  # 模拟崩溃
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        md = A.CtpMarketData(A.CtpConfig(), FakeBus(), {"rb": _instrument()})
        md.subscribe(["rb"])
        await md.start()
        # 监督协程每 2 秒巡检一次，等它发现 worker 退出并重启
        import asyncio

        for _ in range(40):
            if md._restart_count >= 1:  # noqa: SLF001
                break
            await asyncio.sleep(0.1)
        assert md._restart_count >= 1  # noqa: SLF001  # 监督协程已重启过
        _fake_worker.exit_immediately = False
        await md.stop()

    async def test_tick_from_worker_publishes_quote_but_no_bar(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """worker tick 只发 tick/快照，绝不发 md.bar（bar 唯一源 tq_stream）。"""
        import asyncio as _asyncio

        _install_fake_mp(monkeypatch)
        _fake_worker.calls.clear()
        _fake_worker.exit_immediately = False
        _fake_worker.queue_put = [
            {"type": A.READY, "trading_day": "20260101"},
            {"type": A.TICK, "data": _depth_dict("rb", "09:00:10", "3450")},
            {"type": A.TICK, "data": _depth_dict("rb", "09:00:30", "3455")},
            {"type": A.TICK, "data": _depth_dict("rb", "09:01:05", "3460")},
        ]
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        md = A.CtpMarketData(
            A.CtpConfig(account_id=331), bus, {"rb": _instrument()}, interval_minutes=1
        )
        md.subscribe(["rb"])
        await md.start()
        for _ in range(80):
            if len(bus.ctp_snapshots) >= 3:
                break
            await _asyncio.sleep(0.02)
        # CTP 不发布 bar，避免与 TQ 的 md.bar 同 channel 混源
        assert bus.bars == []
        # P1：tick 同时上总线 + 写 Redis 快照（行情中心实时数据源）
        assert len(bus.ticks) == 3
        assert bus.ticks[-1]["symbol"] == "rb"
        # CTP 快照按账号 + 合约写 md:ctp:last，绝不写 TQ 的 md:last
        assert bus.snapshots == []
        assert len(bus.ctp_snapshots) == 3
        assert bus.ctp_snapshots[-1][0] == 331
        assert bus.ctp_snapshots[-1][1] == "rb"
        assert bus.ctp_snapshots[-1][2]["source"] == "ctp"
        assert bus.ctp_snapshots[-1][2]["account_id"] == 331
        # latest_bar 端口读法仍可用（内存聚合，未发布总线）
        assert md.latest_bar("rb", 1) is not None
        await md.stop()

    async def test_pause_then_resume_resubscribes_current_contracts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """窗口外 pause 停 worker；恢复后按当前订阅集合重新订阅。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "trading_day": "20260101"}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        md = A.CtpMarketData(
            A.CtpConfig(),
            FakeBus(),
            {"rb": _instrument("rb"), "cu": _instrument("cu")},
        )
        md.subscribe(["rb"])
        await md.start()
        assert _fake_worker.calls[0][0] == ["rb"]

        assert await md.pause() is True
        assert md._worker is None  # noqa: SLF001

        # 窗口外控制通道仍可追加需求，恢复时必须一并重订
        md.subscribe_contracts(["cu2601"])
        assert await md.resume() is True
        assert _fake_worker.calls[-1][0] == ["rb", "cu2601"]
        await md.stop()


# ---- 报单 ----


class TestCtpTradeGateway:
    async def test_start_spawns_td_worker_and_waits_ready(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """交易侧：起 td worker 子进程（认证链在 worker 内），等 READY 置位。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        assert _fake_worker.calls, "应启动交易 worker"
        _contracts, _lifetime, mode, has_query = _fake_worker.calls[0]
        assert has_query, "交易 worker 必须带独立查询响应队列"
        assert mode == "td"
        assert gw._ready.is_set()  # noqa: SLF001
        assert gw._front_id == 1 and gw._session_id == 2  # noqa: SLF001  # 撤单定位
        await gw.stop()

    async def test_submit_sends_cmd_to_worker_and_returns_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """发单：指令经队列下发 worker（CTP 调用不在父进程）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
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

    async def test_submit_sets_exchange_id_from_instrument(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        import asyncio
        from decimal import Decimal

        from futures_trading.common.instrument import Exchange, Instrument


        gw = A.CtpTradeGateway(
            A.CtpConfig(),
            FakeBus(),
            {"rb": Instrument(symbol="rb", contract="rb2701", name="rb", exchange=Exchange.SHFE,
                              multiplier=Decimal("10"), tick_size=Decimal("1"), margin_rate=Decimal("0.1"))},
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
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        gw = A.CtpTradeGateway(A.CtpConfig(), bus)
        await gw.start()
        order = gw.submit(_command())
        trade = FakeField()
        trade.OrderRef = gw._order_refs[order.order_id]  # noqa: SLF001
        trade.Volume = 2
        trade.Price = 3456.5
        trade.InstrumentID = "rb2601"
        # 柜台回报：先 SUBMITTED
        ack = FakeField()
        ack.OrderRef = gw._order_refs[order.order_id]  # noqa: SLF001
        ack.OrderStatus = "2"
        ack.OrderSubmitStatus = "0"
        ack.StatusMsg = ""
        gw._on_order(  # noqa: SLF001  # 父进程侧回报处理（worker 上报）
            {"OrderRef": ack.OrderRef, "OrderStatus": "2", "OrderSubmitStatus": "0", "StatusMsg": ""}
        )
        assert order.status is OrderStatus.SUBMITTED
        await gw._on_trade(  # noqa: SLF001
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
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), bus, record_sink=records.append)
        await gw.start()
        order = gw.submit(_command())
        ref = gw._order_refs[order.order_id]  # noqa: SLF001
        gw._on_order(  # noqa: SLF001
            {"OrderRef": ref, "FrontID": 1, "SessionID": 2, "OrderStatus": "3",
             "OrderSubmitStatus": "3", "StatusMsg": ""}
        )
        assert order.status is OrderStatus.SUBMITTED
        # 5/3 是同一过渡回报的另一形态：仍是 SUBMITTED，不是 CANCELLED
        gw._on_order(  # noqa: SLF001
            {"OrderRef": ref, "FrontID": 1, "SessionID": 2, "OrderStatus": "5",
             "OrderSubmitStatus": "3", "StatusMsg": ""}
        )
        assert order.status is OrderStatus.SUBMITTED
        assert all(record["status"] != "CANCELLED" for record in records)
        # 对账：本地状态按三件套比较应与柜台一致（无 diff）
        from futures_trading.trading.application.execution.reconciliation import (
            BrokerOrder,
            compare_orders,
        )

        assert compare_orders(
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
        ) == ()
        await gw._on_trade(  # noqa: SLF001
            {"OrderRef": ref, "InstrumentID": "rb2601", "Volume": "2", "Price": "3456.5",
             "TradeID": "T1", "TradeDate": "20261104", "TradeTime": "10:00:00",
             "Direction": "0", "OffsetFlag": "0"}
        )
        assert order.status is OrderStatus.FILLED
        assert records[-1]["status"] == "FILLED"
        await gw.stop()

    async def test_submit_emits_pending_order_record_with_three_tuple(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """提交即写订单投影（PENDING/filled=0，三件套可查）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 11, "session_id": 22}])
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
        assert record["order_ref"] == gw._order_refs[order.order_id]  # noqa: SLF001
        assert (record["front_id"], record["session_id"]) == (11, 22)
        await gw.stop()

    async def test_order_record_carries_broker_times(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """OnRtnOrder 的 InsertTime/TradingDay 原样进入订单投影。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        order = gw.submit(_command())
        ref = gw._order_refs[order.order_id]  # noqa: SLF001
        gw._on_order(  # noqa: SLF001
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

    async def test_rtn_order_sequence_and_reject_projection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """2 → SUBMITTED，成交 1 手 → PARTIAL，3/5 不回退，再成交 → FILLED；拒单带原因。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        order = gw.submit(_command())
        ref = gw._order_refs[order.order_id]  # noqa: SLF001
        gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                      "OrderStatus": "2", "OrderSubmitStatus": "0", "StatusMsg": ""})
        assert order.status is OrderStatus.SUBMITTED
        await gw._on_trade({"OrderRef": ref, "InstrumentID": "rb2601", "Volume": "1",
                            "Price": "3456.5", "TradeID": "T1", "TradeDate": "20261104",
                            "TradeTime": "10:00:00", "Direction": "0", "OffsetFlag": "0"})
        assert order.status is OrderStatus.PARTIAL
        gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                      "OrderStatus": "3", "OrderSubmitStatus": "3", "StatusMsg": ""})
        gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                      "OrderStatus": "5", "OrderSubmitStatus": "3", "StatusMsg": ""})
        assert order.status is OrderStatus.PARTIAL
        await gw._on_trade({"OrderRef": ref, "InstrumentID": "rb2601", "Volume": "1",
                            "Price": "3457.5", "TradeID": "T2", "TradeDate": "20261104",
                            "TradeTime": "10:00:01", "Direction": "0", "OffsetFlag": "0"})
        assert order.status is OrderStatus.FILLED
        assert [record["status"] for record in records] == [
            "PENDING", "SUBMITTED", "PARTIAL", "PARTIAL", "PARTIAL", "FILLED"
        ]  # 3/5 过渡不产生 CANCELLED

        rejected = gw.submit(_command())
        rejected_ref = gw._order_refs[rejected.order_id]  # noqa: SLF001
        gw._on_order({"OrderRef": rejected_ref, "FrontID": 1, "SessionID": 2,
                      "OrderStatus": "2", "OrderSubmitStatus": "4", "StatusMsg": "持仓不足"})
        assert rejected.status is OrderStatus.REJECTED
        assert records[-1]["status"] == "REJECTED"
        assert records[-1]["reject_reason"] == "持仓不足"
        await gw.stop()

    async def test_rtn_order_reject_without_status_msg_gets_fallback_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """OnRtnOrder 拒单 StatusMsg 为空时不得落空原因。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
            gw._on_order(  # noqa: SLF001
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

    async def test_order_error_upgrades_empty_reject_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """先到空 StatusMsg 拒单，真实错误回报必须补齐原因。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
            gw._on_order(  # noqa: SLF001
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
            await gw._handle_report(  # noqa: SLF001
                {
                    "type": A.ORDER_ERROR,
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

    async def test_order_error_without_error_msg_still_non_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ErrorID 有值但 ErrorMsg 为空时也要可读。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
            await gw._handle_report(  # noqa: SLF001
                {
                    "type": A.ORDER_ERROR,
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

    async def test_snapshot_reject_uses_status_msg_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """柜台快照拒单同样用 StatusMsg，而不是固定文案。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        try:
            order = gw.submit(_command())
            gw._apply_status(  # noqa: SLF001
                order,
                OrderStatus.REJECTED,
                {"OrderStatus": "2", "OrderSubmitStatus": "4", "StatusMsg": "持仓不足"},
            )
            assert order.status is OrderStatus.REJECTED
            assert order.reject_reason == "持仓不足"
        finally:
            await gw.stop()

    async def test_late_reject_status_does_not_pollute_filled_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """已 FILLED 的订单收到迟到拒单状态不得写入 reject_reason。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
            await gw._on_trade(  # noqa: SLF001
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
            gw._on_order(  # noqa: SLF001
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

    async def test_cancel_returns_cancelled_for_status_4(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        order = gw.submit(_command())
        ref = gw._order_refs[order.order_id]  # noqa: SLF001
        gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                      "OrderStatus": "2", "OrderSubmitStatus": "0", "StatusMsg": ""})
        gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                      "OrderStatus": "4", "OrderSubmitStatus": "1", "StatusMsg": ""})
        assert order.status is OrderStatus.CANCELLED
        await gw.stop()

    async def test_cancel_uses_three_tuple_from_submit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """撤单必须带提交会话的 FrontID+SessionID+OrderRef，禁止尾号兜底。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 11, "session_id": 22}])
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
        assert values["OrderRef"] == gw._order_refs[order.order_id]  # noqa: SLF001
        assert (values["FrontID"], values["SessionID"]) == (11, 22)
        await gw.stop()

    async def test_cancel_after_restore_uses_persisted_tuple_no_cross_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """两个 order_id 尾号相同但 OrderRef 不同：恢复后撤单不串单。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 11, "session_id": 22}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        rows = [
            {"order_id": "inst-Aabcdefghijkl", "order_ref": "101", "front_id": 7,
             "session_id": 8, "instance_id": "i1", "contract": "rb2601", "symbol": "rb",
             "direction": "LONG", "offset": "OPEN", "quantity": "1",
             "price_type": "LIMIT", "limit_price": "3000", "status": "SUBMITTED",
             "filled_quantity": "0"},
            {"order_id": "inst-Babcdefghijkl", "order_ref": "102", "front_id": 7,
             "session_id": 8, "instance_id": "i1", "contract": "rb2601", "symbol": "rb",
             "direction": "LONG", "offset": "OPEN", "quantity": "1",
             "price_type": "LIMIT", "limit_price": "3000", "status": "SUBMITTED",
             "filled_quantity": "0"},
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

    async def test_cancel_without_order_ref_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        order = gw.submit(_command())
        gw._order_meta.pop(order.order_id)  # noqa: SLF001
        gw._order_refs.pop(order.order_id)  # noqa: SLF001
        with pytest.raises(RuntimeError, match="缺少 OrderRef"):
            gw.cancel(order.order_id)
        await gw.stop()

    async def test_order_ref_is_numeric_and_increasing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SimNow 要求同会话 OrderRef 为递增数字；哈希尾号会被判重复。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        from dataclasses import replace

        first = gw.submit(_command())
        second = gw.submit(replace(_command(), signal_id="s2"))
        r1 = int(gw._order_refs[first.order_id])  # noqa: SLF001
        r2 = int(gw._order_refs[second.order_id])  # noqa: SLF001
        assert str(r1).isdigit() and str(r2).isdigit()
        assert r2 > r1
        await gw.stop()

    async def test_submit_without_session_raises(self) -> None:
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        with pytest.raises(RuntimeError):
            gw.submit(_command())

    async def test_execution_rounds_have_distinct_ids_and_aggregate_fills(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同一 signal 多轮追单必须各有独立 order_id，执行器汇总全部成交。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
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
                orders = list(gw._orders.values())  # noqa: SLF001
                if len(orders) >= count:
                    return orders
                await asyncio.sleep(0.01)
            raise AssertionError(f"等待 {count} 个订单超时")

        try:
            orders = await wait_orders(1)
            first = orders[0]
            await gw._on_trade(  # noqa: SLF001
                {
                    "OrderRef": gw._order_refs[first.order_id],  # noqa: SLF001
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
                        gw._on_order(  # noqa: SLF001
                            {
                                "OrderRef": gw._order_refs[first.order_id],  # noqa: SLF001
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

            await gw._on_trade(  # noqa: SLF001
                {
                    "OrderRef": gw._order_refs[second.order_id],  # noqa: SLF001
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
                if gw._order_refs[first.order_id] in cancel_refs:  # noqa: SLF001
                    break
                await asyncio.sleep(0.01)
            assert gw._order_refs[first.order_id] in cancel_refs  # noqa: SLF001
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
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        # 账号隔离：成交落库要求 payload 带 account_id，使用显式账号配置。
        gw = A.CtpTradeGateway(A.CtpConfig(account_id=331), bus)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
            gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                          "OrderStatus": "2", "OrderSubmitStatus": "0", "StatusMsg": ""})
            gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                          "OrderStatus": "4", "OrderSubmitStatus": "1", "StatusMsg": ""})
            assert order.status is OrderStatus.CANCELLED

            await gw._on_trade({  # noqa: SLF001  # 晚到的部分成交
                "OrderRef": ref, "InstrumentID": "rb2601", "Volume": "1",
                "Price": "3456.5", "TradeID": "P1-6-T1", "TradeDate": "20261104",
                "TradeTime": "10:00:00", "Direction": "0", "OffsetFlag": "0",
            })
            assert order.status is OrderStatus.CANCELLED  # 部分成交不伪造终态
            assert order.filled_quantity == Decimal("1")
            await gw._on_trade({  # noqa: SLF001  # 剩余成交把终态纠正为 FILLED
                "OrderRef": ref, "InstrumentID": "rb2601", "Volume": "1",
                "Price": "3456.5", "TradeID": "P1-6-T2", "TradeDate": "20261104",
                "TradeTime": "10:00:01", "Direction": "0", "OffsetFlag": "0",
            })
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
                await session.execute(
                    select(models.Order).where(models.Order.order_id == order.order_id)
                )
            ).scalars().one()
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
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
            with caplog.at_level("WARNING", logger=A.__name__):
                await gw._handle_report(  # noqa: SLF001
                    {
                        "type": A.ORDER_ERROR,
                        "source": "OnRspOrderInsert",
                        "error_id": 31,
                        "error_msg": "资金不足",
                        "data": {"OrderRef": ref, "InstrumentID": "rb2601"},
                    }
                )
            assert order.status is OrderStatus.REJECTED
            assert records[-1]["status"] == "REJECTED"
            assert "资金不足" in str(records[-1]["reject_reason"])
            assert "source=OnRspOrderInsert" in "\n".join(
                record.getMessage() for record in caplog.records
            )
        finally:
            await gw.stop()

    async def test_action_error_26_does_not_pollute_reject_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ErrorID=26（已全成交/已撤销，不能再撤）不写 reject_reason。

        该结果不是拒单；订单状态保持 SUBMITTED，reject_reason 必须为空，
        否则前端展示与“REJECTED 才应有原因”语义被污染。
        """
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
            gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                          "OrderStatus": "2", "OrderSubmitStatus": "0", "StatusMsg": ""})
            await gw._handle_report(  # noqa: SLF001
                {
                    "type": A.ACTION_ERROR,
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

    async def test_action_error_real_cancel_failure_records_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """对照：真正的撤单失败错误仍写 reject_reason（保证告警不丢）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
            gw._on_order({"OrderRef": ref, "FrontID": 1, "SessionID": 2,
                          "OrderStatus": "2", "OrderSubmitStatus": "0", "StatusMsg": ""})
            await gw._handle_report(  # noqa: SLF001
                {
                    "type": A.ACTION_ERROR,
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
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        try:
            order = gw.submit(_command())
            ref = gw._order_refs[order.order_id]  # noqa: SLF001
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
                await gw._handle_report(  # noqa: SLF001
                    {
                        "type": A.ACTION_ERROR,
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


# ---- 账户 ----


    async def test_cancel_request_then_status_5_marks_cancelled_without_regression(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """cancel() 后收到 OrderStatus=5 → CANCELLED；后续 3/2 不得回退。

        现场：SimNow 7x24 探针撤单柜台 3→5，本地 521/465 长期 SUBMITTED。
        CTP 字段本身无法区分“未成交过渡”和“撤单完成”，用 pending_cancel
        标志把“本系统已发撤单请求”作为区分依据。
        """
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        records: list[dict[str, Any]] = []
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
        await gw.start()
        order = gw.submit(_command())
        ref = gw._order_refs[order.order_id]  # noqa: SLF001
        gw._on_order({  # noqa: SLF001
            "OrderRef": ref,
            "FrontID": 1,
            "SessionID": 2,
            "OrderStatus": "3",
            "OrderSubmitStatus": "3",
            "StatusMsg": "",
        })
        assert order.status is OrderStatus.SUBMITTED
        gw.cancel(order.order_id)
        assert order.order_id in gw._pending_cancel  # noqa: SLF001
        gw._on_order({  # noqa: SLF001
            "OrderRef": ref,
            "FrontID": 1,
            "SessionID": 2,
            "OrderStatus": "5",
            "OrderSubmitStatus": "3",
            "StatusMsg": "",
        })
        assert order.status is OrderStatus.CANCELLED
        assert records[-1]["status"] == "CANCELLED"
        assert order.order_id not in gw._pending_cancel  # noqa: SLF001
        # 终态不回退：迟到的过渡/挂单回报不得把 CANCELLED 改回 SUBMITTED
        for raw in ("3", "2", "5"):
            gw._on_order({  # noqa: SLF001
                "OrderRef": ref,
                "FrontID": 1,
                "SessionID": 2,
                "OrderStatus": raw,
                "OrderSubmitStatus": "3",
                "StatusMsg": "",
            })
            assert order.status is OrderStatus.CANCELLED
        await gw.stop()


class TestCtpAccount:
    async def test_account_balance_requires_balance_not_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Balance 缺失时不得回落 Available；权益查询 fail-closed。"""
        _install_fake_mp(monkeypatch)
        # worker 收到查询指令后把响应写独立查询队列
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_account": [
                {"type": A.ACCOUNT, "data": {"Available": "123456.78"}},
                {"type": A.ACCOUNT_DONE},
            ],
            "query_position": [{"type": A.POSITION_DONE}],
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        account = A.CtpAccount(gw)
        with pytest.raises(RuntimeError, match="Balance"):
            account.balance()
        # 原始资金快照保留 Availability，但绝不冒充 Balance
        assert "Balance" not in gw.account_snapshot()
        assert account.positions() == []
        await gw.stop()

    async def test_account_requires_ready_session(self) -> None:
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        account = A.CtpAccount(gw)
        with pytest.raises(RuntimeError):
            account.balance()


# ---- 查询独立通道 ----
class TestQueryChannelIsolation:
    async def test_position_query_survives_realtime_consumer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """实时消费协程取走 POSITION 后，独立查询仍返回柜台持仓；20/20 不丢。"""
        import asyncio

        _install_fake_mp(monkeypatch)
        _reset_fake_worker(
            [
                {"type": A.READY, "front_id": 1, "session_id": 2},
                # 预置一条 POSITION 到实时队列：旧实现会被 _consume 取走并丢弃
                {"type": A.POSITION, "data": {"InstrumentID": "rb2701", "Position": "9"}},
            ]
        )
        _fake_worker.query_reply_on_cmd = {
            "query_position": [
                {
                    "type": A.POSITION,
                    "data": {
                        "InstrumentID": "rb2701",
                        "PosiDirection": "2",
                        "Position": "3",
                        "TodayPosition": "3",
                        "YdPosition": "0",
                        "PositionProfit": "-120.5",
                    },
                },
                {"type": A.POSITION_DONE},
            ]
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        # 等消费协程取走实时队列里的 POSITION：必须被缓存而不是静默丢弃
        for _ in range(100):
            if gw._last_position_report is not None:  # noqa: SLF001
                break
            await asyncio.sleep(0.02)
        assert gw._last_position_report is not None  # noqa: SLF001
        for _ in range(20):
            rows = await asyncio.to_thread(gw.position_snapshot)
            assert [row["Position"] for row in rows] == ["3"]
            # §7.5：adapter 原样透传柜台逐持仓浮盈，供 API 标 BROKER。
            assert rows[0]["PositionProfit"] == "-120.5"
        await gw.stop()

    async def test_query_timeout_is_not_empty_snapshot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """查询未收到 DONE 必须超时失败，不能当“柜台无持仓”。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {"query_position": []}
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        with pytest.raises(TimeoutError):
            gw._query(A.POSITION, A.POSITION, A.POSITION_DONE, timeout=0.3)  # noqa: SLF001
        await gw.stop()

    def test_worker_uses_parent_request_id_for_query(self) -> None:
        """查询 request_id 由父进程指定（worker 从 values 读取），响应可关联。"""
        calls: list[int] = []

        class _Api:
            def ReqQryInvestorPosition(self, _field: Any, request_id: int) -> None:
                calls.append(request_id)

        W._CMD_STATE["req_id"] = 0  # noqa: SLF001
        W._handle_cmd(  # noqa: SLF001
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

    async def test_balance_snapshot_returns_balance_not_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """equity 取 Balance（客户权益），Available 单独返回。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_account": [
                {
                    "type": A.ACCOUNT,
                    "data": {"Balance": "100000.00", "Available": "80000.00"},
                },
                {"type": A.ACCOUNT_DONE},
            ]
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        assert gw.balance_snapshot() == Decimal("100000.00")
        assert gw.available_snapshot() == Decimal("80000.00")
        assert gw.account_snapshot()["Balance"] == "100000.00"
        await gw.stop()

    async def test_query_error_raises_and_keeps_snapshot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """柜台查询 ErrorID!=0 必须抛错，不能当空快照覆盖。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_order": [
                {
                    "type": A.QUERY_ERROR,
                    "error_id": 7,
                    "error_msg": "查询权限不足",
                }
            ],
            "query_position": [
                {
                    "type": A.QUERY_ERROR,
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
        assert gw._positions == []  # noqa: SLF001 - 不写入空快照
        with pytest.raises(RuntimeError, match="query_order ErrorID=7"):
            await gw.reconciliation_snapshot()
        await gw.stop()

    async def test_reconciliation_snapshot_uses_query_queue(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """对账四类查询都从独立队列取响应（不依赖实时消费者）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_order": [
                {"type": A.ORDER_SNAPSHOT, "data": {"OrderRef": "101", "InstrumentID": "rb2701"}},
                {"type": A.ORDER_SNAPSHOT_DONE},
            ],
            "query_trade": [
                {"type": A.TRADE_SNAPSHOT, "data": {"TradeID": "T1", "OrderRef": "101"}},
                {"type": A.TRADE_SNAPSHOT_DONE},
            ],
            "query_position": [
                {"type": A.POSITION, "data": {"InstrumentID": "rb2701", "Position": "1"}},
                {"type": A.POSITION_DONE},
            ],
            "query_account": [
                {"type": A.ACCOUNT, "data": {"TradingDay": "20261111", "Balance": "100000.00"}},
                {"type": A.ACCOUNT_DONE},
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
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_order": [
                {"type": A.ORDER_SNAPSHOT, "data": {"OrderRef": "101", "InstrumentID": "rb2701"}},
                {"type": A.ORDER_SNAPSHOT_DONE},
            ],
            "query_trade": [
                {"type": A.TRADE_SNAPSHOT, "data": {"TradeID": "T1", "OrderRef": "101"}},
                {"type": A.TRADE_SNAPSHOT_DONE},
            ],
            "query_position": [
                {"type": A.POSITION, "data": {"InstrumentID": "rb2701", "Position": "1"}},
                {"type": A.POSITION_DONE},
            ],
            "query_account": [
                {"type": A.ACCOUNT, "data": {"TradingDay": "20261111", "Balance": "100000.00"}},
                {"type": A.ACCOUNT_DONE},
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
    async def test_ready_after_restart_bumps_epoch_and_notifies(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": A.READY, "front_id": 1, "session_id": 2}])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        resets: list[int] = []
        gw = A.CtpTradeGateway(
            A.CtpConfig(), FakeBus(), on_session_reset=lambda: resets.append(gw.session_epoch)
        )
        await gw.start()
        assert gw.session_epoch == 1  # 首次就绪
        assert resets == []  # 首次不触发“重启”同步

        await gw._handle_report({"type": A.READY, "front_id": 3, "session_id": 4})  # noqa: SLF001
        assert gw.session_epoch == 2
        assert resets == [2]  # 重启 READY 触发上层修复

        await gw._handle_report({"type": A.DISCONNECTED, "reason": 4097})  # noqa: SLF001
        assert gw.session_epoch == 3
        assert gw.ready is False
        with pytest.raises(RuntimeError, match="未就绪"):
            gw.submit(_command())
        await gw.stop()


# ---- F-114：认证/登录失败后的会话自愈 ----
class _AliveWorker:
    exitcode = 0

    def is_alive(self) -> bool:
        return True


class TestAuthFailureRecovery:
    async def test_auth_error_fail_closes_bumps_epoch_and_recovers_on_ready(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """认证/登录失败：清 ready + 推进 epoch；恢复 READY 后重新同步并 ready。"""
        resets: list[int] = []
        gw = A.CtpTradeGateway(
            A.CtpConfig(), FakeBus(), on_session_reset=lambda: resets.append(gw.session_epoch)
        )
        gw._worker = _AliveWorker()  # noqa: SLF001
        gw._ready.set()  # noqa: SLF001
        gw.session_epoch = 1

        with caplog.at_level(logging.ERROR, logger=A.logger.name):
            await gw._handle_report(  # noqa: SLF001
                {
                    "type": A.AUTH_ERROR,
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
        await gw._handle_report(  # noqa: SLF001
            {"type": A.READY, "front_id": 5, "session_id": 6}
        )
        assert gw.ready is True
        assert gw.session_epoch == 3
        assert resets == [3]
        assert gw._failure_streak == 0  # noqa: SLF001

    def test_restart_backoff_is_bounded(self) -> None:
        """连续失败按 0/2/4/…/60s 退避，避免窗口外重启风暴。"""
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        delays: list[float] = []
        for streak in range(1, 9):
            gw._failure_streak = streak  # noqa: SLF001
            delays.append(gw._restart_delay())  # noqa: SLF001

        assert delays == [0.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]

        # 长时间停服（失败次数很大）不得让 2**n 溢出，也不得无限等待
        gw._failure_streak = 10_000  # noqa: SLF001
        assert gw._restart_delay() == 60.0  # noqa: SLF001


    async def test_supervisor_defers_restart_during_backoff(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """worker 退出后按失败次数退避重建（本例第 5 次 → 16s 内不重建）。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([])
        _fake_worker.exit_immediately = True
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        gw._failure_streak = 4  # noqa: SLF001
        gw._loop = asyncio.get_running_loop()  # noqa: SLF001
        gw._start_worker()  # noqa: SLF001
        gw._supervisor = asyncio.create_task(gw._supervise())  # noqa: SLF001
        try:
            await asyncio.sleep(2.5)
            assert gw._restart_count == 1  # noqa: SLF001
            assert gw._failure_streak == 5  # noqa: SLF001
            assert gw._restart_delay() == 16.0  # noqa: SLF001
            # 退避期内不重建：旧 worker 仍是已退出实例
            assert gw._worker is not None and not gw._worker.is_alive()  # noqa: SLF001
        finally:
            gw._stopping = True  # noqa: SLF001
            supervisor = gw._supervisor  # noqa: SLF001
            assert supervisor is not None
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor



# ---- P1：worker 重启队列残留 ----
class TestWorkerRestartQueues:
    async def test_restart_rebuilds_channels_and_discards_stale_submit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """worker 重启重建指令/查询队列：旧 submit 不会在新会话执行。"""
        import queue as _queue

        _install_fake_mp(monkeypatch)
        _reset_fake_worker([])
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        old_cmd = _queue.Queue()
        old_query = _queue.Queue()
        gw._cmd_queue = old_cmd  # noqa: SLF001
        gw._query_queue = old_query  # noqa: SLF001
        gw._query_stale = [{"type": A.POSITION}]  # noqa: SLF001
        gw._ready.set()  # noqa: SLF001
        old_cmd.put({"action": "submit", "values": {"OrderRef": "stale"}})
        old_query.put({"type": A.POSITION, "request_id": 1, "data": {"InstrumentID": "rb2701"}})

        gw._restart_worker()  # noqa: SLF001
        try:
            assert gw._cmd_queue is not old_cmd  # noqa: SLF001
            assert gw._query_queue is not old_query  # noqa: SLF001
            assert gw._cmd_queue.empty()  # noqa: SLF001
            assert gw._query_queue.empty()  # noqa: SLF001
            assert gw._query_stale == []  # noqa: SLF001
            assert gw.ready is False  # 新 worker 未 READY 前 fail-closed
        finally:
            await gw.stop()

    async def test_query_bound_to_old_queue_times_out_after_restart(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """旧查询绑定重启前队列：不会读到新会话响应，必须明确超时。"""
        import queue as _queue
        import threading

        class _AliveWorker:
            exitcode = 0

            def is_alive(self) -> bool:
                return True

        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        gw._worker = _AliveWorker()  # noqa: SLF001
        gw._ready.set()  # noqa: SLF001
        old_query = _queue.Queue()
        gw._cmd_queue = _queue.Queue()  # noqa: SLF001
        gw._query_queue = old_query  # noqa: SLF001
        errors: list[BaseException] = []

        def _run() -> None:
            try:
                gw._query(  # noqa: SLF001
                    A.POSITION, A.POSITION, A.POSITION_DONE, timeout=0.5
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        # 模拟 worker 重启：父进程换新查询队列，并把“看起来匹配”的新响应
        # 放进新队列；旧查询若读新队列会串响应，正确实现应继续等旧队列。
        new_query = _queue.Queue()
        gw._query_queue = new_query  # noqa: SLF001
        new_query.put({"type": A.POSITION, "request_id": 1, "data": {"InstrumentID": "wrong"}})
        new_query.put({"type": A.POSITION_DONE, "request_id": 1})
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], TimeoutError)



def test_order_snapshot_fields_include_insert_time_and_trading_day() -> None:
    """订单快照必须带 InsertTime/TradingDay，否则业务键时间校验恒真。"""
    assert "InsertTime" in W._ORDER_FIELDS
    assert "TradingDay" in W._ORDER_FIELDS
