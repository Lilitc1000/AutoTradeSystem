"""CTP 适配器测试共享 Fake openctp 模块、替身与装配助手。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.instrument import Instrument
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Price, Quantity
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

    async def save_ctp_quote_snapshot(self, account_id: int, contract: str, payload: dict[str, Any]) -> None:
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

        self._thread = _threading.Thread(target=self.target, args=self.args, kwargs=self.kwargs, daemon=True)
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


class _FakeWorker:
    """Fake CTP worker：塞预设回报 + 记录父进程下发的指令。

    query_q：查询响应独立队列；与真实 worker 一样，查询响应
    只写这里，实时回报只写 q。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], float | None, str, bool]] = []
        self.queue_put: list[dict[str, Any]] = []
        self.commands: list[Any] = []
        self.reply_on_cmd: list[dict[str, Any]] = []
        self.query_reply_on_cmd: dict[str, list[dict[str, Any]]] = {}
        self.exit_immediately = False

    def __call__(  # noqa: PLR0913 - 对齐真 worker 签名
        self,
        q: Any,
        cmd_q: Any,
        config: Any,
        contracts: list[str],
        lifetime: float | None = None,
        mode: str = "md",
        query_q: Any = None,
    ) -> None:
        self.calls.append((list(contracts), lifetime, mode, query_q is not None))
        for item in self.queue_put:
            q.put(item)
        if self.exit_immediately:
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
            self.commands.append(cmd)
            # 按需触发预设回报（submit → 委托/成交回报）
            for item in self.reply_on_cmd:
                q.put(item)
            # 查询响应：与真实 worker 一致只走 query_q，并回填 request_id
            # （真实 worker 从 values["request_id"] 取，见 worker._handle_cmd）
            replies = self.query_reply_on_cmd.get(cmd.get("action"))
            if replies:
                values = cmd.get("values") or {}
                request_id = values.get("request_id") or cmd.get("request_id")
                target = query_q if query_q is not None else q
                for item in replies:
                    target.put({**item, "request_id": request_id})


def _reset_fake_worker(queue_put: list[dict[str, Any]]) -> None:
    """重置 Fake worker 状态（每个用例前调用）。"""
    _fake_worker.calls.clear()
    _fake_worker.commands.clear()
    _fake_worker.reply_on_cmd = []
    _fake_worker.query_reply_on_cmd = {}
    _fake_worker.queue_put = queue_put
    _fake_worker.exit_immediately = False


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


async def _start_trade_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[A.CtpTradeGateway, list[dict[str, Any]], Any, str]:
    """启动 fake worker 网关并提交一笔委托，返回 (网关, 投影记录, 订单, OrderRef)。"""
    _install_fake_mp(monkeypatch)
    _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
    monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
    records: list[dict[str, Any]] = []
    gateway = A.CtpTradeGateway(A.CtpConfig(), FakeBus(), record_sink=records.append)
    await gateway.start()
    order = gateway.submit(_command())
    return gateway, records, order, gateway._order_refs[order.order_id]


# ---- F-114：认证/登录失败后的会话自愈 ----
class _AliveWorker:
    exitcode = 0

    def is_alive(self) -> bool:
        return True


_fake_worker = _FakeWorker()
