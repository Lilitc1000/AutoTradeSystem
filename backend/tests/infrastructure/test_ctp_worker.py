"""CTP worker 子进程诊断回调测试（Fake openctp 模块，不依赖真库/真柜台）。

覆盖 B-009 诊断补丁：
- 报单错误快照扩展后必须带 ExchangeID/BrokerID/报单条件等全字段；
- OnRspError 不得静默，有错误码时写入既有 order_error 通道；
- field=None / pRspInfo=None 时快照与回调都不能崩。
"""

from __future__ import annotations

import queue
import sys
import types
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.trading.infrastructure.ctp import worker as W


class _FakeField:
    """CTP 字段对象替身（setattr 任意属性）。"""


class _FakeRspInfo:
    def __init__(self, error_id: int = 0, msg: str = "") -> None:
        self.ErrorID = error_id
        self.ErrorMsg = msg


class _FakeLogin:
    FrontID = 11
    SessionID = 22
    TradingDay = "20261107"


class _FakeTraderApi:
    """openctp CThostFtdcTraderApi 的最小替身：登录链 + 回调触发。"""

    instances: list[_FakeTraderApi] = []
    on_ready: Any = None

    def __init__(self, flow_dir: str) -> None:
        self.flow_dir = flow_dir
        self.spi: Any = None
        self.calls: list[tuple[str, Any]] = []
        _FakeTraderApi.instances.append(self)

    @classmethod
    def CreateFtdcTraderApi(cls, flow_dir: str) -> _FakeTraderApi:
        return cls(flow_dir)

    def RegisterSpi(self, spi: Any) -> None:
        self.spi = spi

    def RegisterFront(self, addr: str) -> None:
        self.calls.append(("RegisterFront", addr))

    def SubscribePrivateTopic(self, _topic: int) -> None:
        return

    def SubscribePublicTopic(self, _topic: int) -> None:
        return

    def Init(self) -> None:
        self.calls.append(("Init", None))
        self.spi.OnFrontConnected()

    def ReqAuthenticate(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqAuthenticate", field))
        self.spi.OnRspAuthenticate(_FakeField(), _FakeRspInfo(0), request_id, True)

    def ReqUserLogin(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqUserLogin", field))
        self.spi.OnRspUserLogin(_FakeLogin(), _FakeRspInfo(0), request_id, True)

    def ReqSettlementInfoConfirm(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqSettlementInfoConfirm", field))
        self.spi.OnRspSettlementInfoConfirm(_FakeField(), _FakeRspInfo(0), request_id, True)
        if _FakeTraderApi.on_ready is not None:
            _FakeTraderApi.on_ready(self.spi)

    def Release(self) -> None:
        self.calls.append(("Release", None))


def _install_fake_trader(monkeypatch: pytest.MonkeyPatch) -> None:
    """把 openctp_ctp.thosttraderapi 替换为替身（容器内已装真包也覆盖）。"""
    module = types.ModuleType("openctp_ctp.thosttraderapi")
    for name in (
        "CThostFtdcInputOrderActionField",
        "CThostFtdcInputOrderField",
        "CThostFtdcQryInvestorPositionField",
        "CThostFtdcQryOrderField",
        "CThostFtdcQryTradeField",
        "CThostFtdcQryTradingAccountField",
        "CThostFtdcReqAuthenticateField",
        "CThostFtdcReqUserLoginField",
        "CThostFtdcSettlementInfoConfirmField",
    ):
        setattr(module, name, _FakeField)
    module.CThostFtdcTraderApi = _FakeTraderApi  # type: ignore[attr-defined]
    module.CThostFtdcTraderSpi = _FakeField  # type: ignore[attr-defined]

    package = types.ModuleType("openctp_ctp")
    package.__path__ = []  # type: ignore[attr-defined]
    package.thosttraderapi = module  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openctp_ctp", package)
    monkeypatch.setitem(sys.modules, "openctp_ctp.thosttraderapi", module)


def _config(tmp_path: Any) -> SimpleNamespace:
    return SimpleNamespace(
        broker_id="9999",
        user_id="probe-user",
        app_id="probe-app",
        auth_code="0" * 16,
        password="not-a-real-credential",
        trade_front="tcp://127.0.0.1:1",
        flow_dir=str(tmp_path),
    )


def _run_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, on_ready: Any) -> queue.Queue[dict[str, Any]]:
    """跑一次 _run_td（长存活 50ms），登录链完成后由 on_ready 触发回调。"""
    _install_fake_trader(monkeypatch)
    _FakeTraderApi.instances.clear()
    monkeypatch.setattr(_FakeTraderApi, "on_ready", on_ready)
    # 测试线程不安装真实信号处理器（会覆盖 pytest 进程的 SIGINT 处理）
    monkeypatch.setattr(W, "_install_signal_handlers", lambda _stop: None)
    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    W._run_td(q, cmd_q, _config(tmp_path), lifetime=0.05)
    return q


def _drain(q: queue.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            return items


def _order_input(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "OrderRef": "101",
        "InstrumentID": "rb2701",
        "Direction": "1",
        "CombOffsetFlag": "1",
        "LimitPrice": 2950.0,
        "VolumeTotalOriginal": 1,
        "RequestID": 9,
        "ExchangeID": "SHFE",
        "BrokerID": "9999",
        "InvestorID": "probe-user",
        "UserID": "probe-user",
        "CombHedgeFlag": "1",
        "OrderPriceType": "2",
        "TimeCondition": "3",
        "VolumeCondition": "1",
        "MinVolume": 1,
        "ContingentCondition": "1",
        "ForceCloseReason": "0",
        "IPAddress": "127.0.0.1",
        "MacAddress": "00:11:22:33:44:55",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_order_input_snapshot_includes_tts_diagnostic_fields() -> None:
    """B-009：错误快照必须能看清实际提交的交易所/报单条件字段。"""
    snapshot = W._snapshot(_order_input(), W._ORDER_INPUT_FIELDS)

    for field in (
        "ExchangeID",
        "BrokerID",
        "InvestorID",
        "UserID",
        "CombHedgeFlag",
        "OrderPriceType",
        "TimeCondition",
        "VolumeCondition",
        "MinVolume",
        "ContingentCondition",
        "ForceCloseReason",
        "IPAddress",
        "MacAddress",
    ):
        assert field in snapshot, f"错误快照缺少诊断字段 {field}"
    assert snapshot["ExchangeID"] == "SHFE"
    assert snapshot["OrderPriceType"] == "2"
    assert snapshot["IPAddress"] == "127.0.0.1"


def test_snapshot_with_none_field_returns_empty_dict() -> None:
    """OnRspError 没有请求字段；_snapshot(None) 必须安全返回空快照。"""
    assert W._snapshot(None, W._ORDER_INPUT_FIELDS) == {}


def test_on_rsp_order_insert_error_carries_full_request_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """OnRspOrderInsert 拒单消息保留错误码 + 全字段快照（父进程可落投影）。"""
    error = _FakeRspInfo(1009, "CTP:平仓量超过持仓量")

    def on_ready(spi: Any) -> None:
        spi.OnRspOrderInsert(_order_input(), error, 7, True)

    q = _run_worker(monkeypatch, tmp_path, on_ready)
    reports = [item for item in _drain(q) if item["type"] == W.ORDER_ERROR]

    assert len(reports) == 1
    report = reports[0]
    assert report["source"] == "OnRspOrderInsert"
    assert report["error_id"] == 1009
    assert report["error_msg"] == "CTP:平仓量超过持仓量"
    assert report["data"]["ExchangeID"] == "SHFE"
    assert report["data"]["CombOffsetFlag"] == "1"
    assert report["data"]["OrderRef"] == "101"


def test_on_rsp_error_is_not_silent_and_reports_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """OnRspError 必须进入既有错误通道，带来源与错误码（父进程能收到）。"""
    error = _FakeRspInfo(1009, "CTP:请求参数错误")

    def on_ready(spi: Any) -> None:
        spi.OnRspError(error, 8, True)

    q = _run_worker(monkeypatch, tmp_path, on_ready)
    reports = [item for item in _drain(q) if item["type"] == W.ORDER_ERROR]

    assert len(reports) == 1
    report = reports[0]
    assert report["source"] == "OnRspError"
    assert report["error_id"] == 1009
    assert report["error_msg"] == "CTP:请求参数错误"
    # 无关联请求字段：空快照，父进程匹配不到订单时只告警，不改状态机
    assert report["data"] == {}


def test_on_rsp_error_without_error_id_does_not_emit_or_raise(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """pRspInfo=None/ErrorID=0 时无可传递信息，只告警，不产生假错误。"""

    def on_ready(spi: Any) -> None:
        spi.OnRspError(None, 9, True)
        spi.OnRspError(_FakeRspInfo(0, ""), 10, True)

    q = _run_worker(monkeypatch, tmp_path, on_ready)
    reports = [item for item in _drain(q) if item["type"] == W.ORDER_ERROR]

    assert reports == []
