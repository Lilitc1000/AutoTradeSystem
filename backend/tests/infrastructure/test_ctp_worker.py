"""CTP worker 子进程诊断回调测试（Fake openctp 模块，不依赖真库/真柜台）。

覆盖 B-009 诊断补丁：
- 报单错误快照扩展后必须带 ExchangeID/BrokerID/报单条件等全字段；
- OnRspError 不得静默，有错误码时写入既有 order_error 通道；
- field=None / pRspInfo=None 时快照与回调都不能崩。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import queue
import sys
import threading
import types
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.trading.infrastructure.ctp import adapters as A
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
    # F-114：认证/登录失败注入（None=成功）；silent_auth 模拟回调丢失。
    auth_rsp: _FakeRspInfo | None = None
    login_rsp: _FakeRspInfo | None = None
    silent_auth = False
    # 模拟结算单确认回调迟到（abort 之后才到，验证不得产生假 READY）
    silent_confirm = False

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
        if _FakeTraderApi.silent_auth:
            return  # 模拟 4097 后无任何回调：靠 worker 就绪超时兜底
        rsp = _FakeTraderApi.auth_rsp or _FakeRspInfo(0)
        self.spi.OnRspAuthenticate(_FakeField(), rsp, request_id, True)

    def ReqUserLogin(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqUserLogin", field))
        rsp = _FakeTraderApi.login_rsp or _FakeRspInfo(0)
        self.spi.OnRspUserLogin(_FakeLogin(), rsp, request_id, True)

    def ReqSettlementInfoConfirm(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqSettlementInfoConfirm", field))
        if _FakeTraderApi.silent_confirm:
            return  # 回调迟到/丢失：由 watchdog 超时兜底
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
        "CThostFtdcQrySettlementInfoField",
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


def _config(
    tmp_path: Any, *, app_id: str = "probe-app", auth_code: str = "0" * 16
) -> SimpleNamespace:
    return SimpleNamespace(
        broker_id="9999",
        user_id="probe-user",
        app_id=app_id,
        auth_code=auth_code,
        password="not-a-real-credential",
        trade_front="tcp://127.0.0.1:1",
        flow_dir=str(tmp_path),
    )


def _install_worker_doubles(
    monkeypatch: pytest.MonkeyPatch,
    *,
    on_ready: Any,
    auth_rsp: _FakeRspInfo | None,
    login_rsp: _FakeRspInfo | None,
    silent_auth: bool,
    silent_confirm: bool,
) -> None:
    _install_fake_trader(monkeypatch)
    _FakeTraderApi.instances.clear()
    monkeypatch.setattr(_FakeTraderApi, "on_ready", on_ready)
    monkeypatch.setattr(_FakeTraderApi, "auth_rsp", auth_rsp)
    monkeypatch.setattr(_FakeTraderApi, "login_rsp", login_rsp)
    monkeypatch.setattr(_FakeTraderApi, "silent_auth", silent_auth)
    monkeypatch.setattr(_FakeTraderApi, "silent_confirm", silent_confirm)
    # 测试线程不安装真实信号处理器（会覆盖 pytest 进程的 SIGINT 处理）
    monkeypatch.setattr(W, "_install_signal_handlers", lambda _stop: None)


def _run_worker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    on_ready: Any = None,
    *,
    auth_rsp: _FakeRspInfo | None = None,
    login_rsp: _FakeRspInfo | None = None,
    silent_auth: bool = False,
    silent_confirm: bool = False,
    lifetime: float = 0.05,
) -> queue.Queue[dict[str, Any]]:
    """在当前线程跑一次 _run_td（默认存活 50ms），登录链完成后由 on_ready 触发回调。"""
    _install_worker_doubles(
        monkeypatch,
        on_ready=on_ready,
        auth_rsp=auth_rsp,
        login_rsp=login_rsp,
        silent_auth=silent_auth,
        silent_confirm=silent_confirm,
    )
    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    query_q: queue.Queue[dict[str, Any]] = queue.Queue()
    W._run_td(q, cmd_q, _config(tmp_path), lifetime=lifetime, query_q=query_q)
    return q


def _start_worker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    on_ready: Any = None,
    *,
    auth_rsp: _FakeRspInfo | None = None,
    login_rsp: _FakeRspInfo | None = None,
    silent_auth: bool = False,
    silent_confirm: bool = False,
    lifetime: float | None = None,
) -> tuple[queue.Queue[dict[str, Any]], threading.Thread]:
    """在独立线程跑 _run_td；lifetime=None 用于证明失败路径会主动退出。"""
    _install_worker_doubles(
        monkeypatch,
        on_ready=on_ready,
        auth_rsp=auth_rsp,
        login_rsp=login_rsp,
        silent_auth=silent_auth,
        silent_confirm=silent_confirm,
    )
    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    query_q: queue.Queue[dict[str, Any]] = queue.Queue()
    thread = threading.Thread(
        target=W._run_td,
        args=(q, cmd_q, _config(tmp_path)),
        kwargs={"lifetime": lifetime, "query_q": query_q},
        daemon=True,
    )
    thread.start()
    return q, thread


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


# ---- F-114：认证/登录失败后必须重建（不能只 return 僵死） ----

def test_empty_app_id_and_auth_code_still_authenticate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """账号关闭认证时 AppID/AuthCode 为空：仍发 ReqAuthenticate 并原样带空值。"""
    _install_worker_doubles(
        monkeypatch,
        on_ready=None,
        auth_rsp=None,
        login_rsp=None,
        silent_auth=False,
        silent_confirm=False,
    )
    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    query_q: queue.Queue[dict[str, Any]] = queue.Queue()
    W._run_td(
        q,
        cmd_q,
        _config(tmp_path, app_id="", auth_code=""),
        lifetime=0.05,
        query_q=query_q,
    )

    api = _FakeTraderApi.instances[-1]
    auth_fields = [field for name, field in api.calls if name == "ReqAuthenticate"]
    assert len(auth_fields) == 1
    assert auth_fields[0].AppID == ""
    assert auth_fields[0].AuthCode == ""
    # 认证链必须继续登录并 READY，不能因空值跳过或短路。
    assert any(name == "ReqUserLogin" for name, _ in api.calls)
    assert any(item["type"] == W.READY for item in _drain(q))


def test_auth_failure_reports_error_and_exits_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """认证失败 7：上报 AUTH_ERROR 并主动退出（lifetime=None，不靠存活期到点）。"""
    with caplog.at_level(logging.ERROR, logger=W.logger.name):
        q, thread = _start_worker(
            monkeypatch, tmp_path, auth_rsp=_FakeRspInfo(7, "CTP:认证失败"), lifetime=None
        )
        thread.join(timeout=5)

    assert not thread.is_alive(), "认证失败后 worker 必须主动退出以供父进程重建"
    items = _drain(q)
    errors = [item for item in items if item["type"] == W.AUTH_ERROR]
    assert errors == [
        {
            "type": W.AUTH_ERROR,
            "source": "OnRspAuthenticate",
            "error_id": 7,
            "error_msg": "CTP:认证失败",
        }
    ]
    # 认证失败不得继续登录/就绪；worker 必须走 finally Release() 退出
    api = _FakeTraderApi.instances[-1]
    assert not any(call[0] == "ReqUserLogin" for call in api.calls)
    assert not any(item["type"] == W.READY for item in items)
    assert any(call[0] == "Release" for call in api.calls)
    assert "OnRspAuthenticate" in caplog.text
    assert "error_id=7" in caplog.text


def test_login_failure_reports_error_and_exits_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """认证通过但登录失败 8：同样主动退出（lifetime=None），不能静默 return。"""
    q, thread = _start_worker(
        monkeypatch, tmp_path, login_rsp=_FakeRspInfo(8, "CTP:登录失败"), lifetime=None
    )
    thread.join(timeout=5)

    assert not thread.is_alive()
    items = _drain(q)
    errors = [item for item in items if item["type"] == W.AUTH_ERROR]
    assert len(errors) == 1
    assert errors[0]["source"] == "OnRspUserLogin"
    assert errors[0]["error_id"] == 8
    api = _FakeTraderApi.instances[-1]
    assert not any(call[0] == "ReqSettlementInfoConfirm" for call in api.calls)
    assert any(call[0] == "Release" for call in api.calls)


def test_ready_timeout_triggers_worker_rebuild(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """认证请求无响应（4097 后无回调）：watchdog 主动退出（lifetime=None）。"""
    monkeypatch.setattr(W, "_TD_READY_TIMEOUT", 0.1)
    q, thread = _start_worker(monkeypatch, tmp_path, silent_auth=True, lifetime=None)
    thread.join(timeout=5)

    assert not thread.is_alive(), "就绪超时必须主动退出等父进程重建"
    items = _drain(q)
    errors = [item for item in items if item["type"] == W.AUTH_ERROR]
    assert len(errors) == 1
    assert errors[0]["source"] == "ready_timeout"
    assert errors[0]["error_id"] == 0
    api = _FakeTraderApi.instances[-1]
    assert any(call[0] == "Release" for call in api.calls)


def test_disconnect_without_reconnect_triggers_timeout_rebuild(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """READY 后 4097 断线且 CTP 不再回调：watchdog 重新计时并主动退出。"""
    monkeypatch.setattr(W, "_TD_READY_TIMEOUT", 0.2)

    def on_ready(spi: Any) -> None:
        spi.OnFrontDisconnected(4097)

    q, thread = _start_worker(monkeypatch, tmp_path, on_ready, lifetime=None)
    thread.join(timeout=5)

    assert not thread.is_alive()
    items = _drain(q)
    assert any(item["type"] == W.READY for item in items)
    assert any(item["type"] == W.DISCONNECTED for item in items)
    errors = [item for item in items if item["type"] == W.AUTH_ERROR]
    assert len(errors) == 1
    assert errors[0]["source"] == "ready_timeout"


def test_ready_session_survives_beyond_timeout_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """已 READY 的会话不得被 watchdog 误杀（保持超过超时周期仍存活）。"""
    monkeypatch.setattr(W, "_TD_READY_TIMEOUT", 0.2)
    q, thread = _start_worker(monkeypatch, tmp_path, lifetime=1.2)

    thread.join(timeout=0.8)  # 超过 3 个超时周期
    assert thread.is_alive(), "READY 后 watchdog 不应触发重建"
    assert not any(item["type"] == W.AUTH_ERROR for item in _drain(q))

    thread.join(timeout=3)
    assert not thread.is_alive()  # lifetime 到点正常退出


def test_late_ready_after_abort_is_not_emitted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """abort 之后迟到的结算单确认不得再发 READY（避免 AUTH_ERROR 后假就绪）。"""
    monkeypatch.setattr(W, "_TD_READY_TIMEOUT", 0.1)
    q, thread = _start_worker(monkeypatch, tmp_path, silent_confirm=True, lifetime=None)
    thread.join(timeout=5)
    assert not thread.is_alive()

    items = _drain(q)
    assert any(item["type"] == W.AUTH_ERROR for item in items)
    assert not any(item["type"] == W.READY for item in items)

    # 会话已放弃后迟到的确认回调：必须被 stop 检查拦住
    api = _FakeTraderApi.instances[-1]
    api.spi.OnRspSettlementInfoConfirm(_FakeField(), _FakeRspInfo(0), 3, True)
    assert not any(item["type"] == W.READY for item in _drain(q))


# ---- F-115：CTP 字段按 UTF-8 字节限长，worker/CtpConfig 启动前 fail-fast ----

def test_worker_rejects_overlong_config_before_ctp_init(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """配置超长必须在 import CTP/构造字段前失败，不能是 SWIG setter 的裸 TypeError。"""
    _install_fake_trader(monkeypatch)
    _FakeTraderApi.instances.clear()
    config = _config(tmp_path)
    config.user_id = "1" * 13

    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    with pytest.raises(ValidationError, match=r"user_id.*13 字节 > 12"):
        W.run_ctp_worker(q, cmd_q, config, [], lifetime=1, mode="td")

    assert _FakeTraderApi.instances == [], "非法配置不得 import/实例化 CTP"
    assert _drain(q) == []


def test_worker_counts_utf8_bytes_for_multibyte_user_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """5 个汉字 = 15 字节；按字符数（5）会漏判。"""
    _install_fake_trader(monkeypatch)
    _FakeTraderApi.instances.clear()
    config = _config(tmp_path)
    config.user_id = "资金账号超"

    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    with pytest.raises(ValidationError, match=r"user_id.*15 字节 > 12"):
        W.run_ctp_worker(q, cmd_q, config, [], lifetime=1, mode="td")

    assert _FakeTraderApi.instances == []


def test_ctp_config_construction_does_not_validate_path_specific_fields() -> None:
    """CtpConfig 构造期不统一校验：md 路径不使用 app_id/auth_code。"""
    config = A.CtpConfig(app_id="a" * 33, auth_code="a" * 17)
    assert config.app_id == "a" * 33

    # md 登录只用 broker/user/password，不碰无关的超长字段。
    config.validate("md")
    with pytest.raises(ValidationError, match=r"app_id.*33 字节 > 32"):
        config.validate("td")


def test_ctp_config_rejects_overlong_field_on_td_path() -> None:
    with pytest.raises(ValidationError, match=r"broker_id.*11 字节 > 10"):
        A.CtpConfig(broker_id="1" * 11).validate("td")


def test_ctp_md_worker_start_ignores_unused_overlong_auth_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """md_gateway 路径不因账号里无关的 auth_code 超长被误杀。"""
    import multiprocessing
    import queue as _queue

    class _FakeCtx:
        def Queue(self) -> _queue.Queue[Any]:
            return _queue.Queue()

        def Process(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(pid=4242, start=lambda: None)

    monkeypatch.setattr(multiprocessing, "get_context", lambda _name: _FakeCtx())
    monkeypatch.setattr(A, "run_ctp_worker", lambda *_a, **_k: None)
    config = A.CtpConfig(
        app_id="a" * 33,
        auth_code="a" * 17,
        flow_dir=str(tmp_path),
    )
    md = A.CtpMarketData(config, object(), {"rb": SimpleNamespace()})
    md._start_worker()  # noqa: SLF001 - 只验证 spawn 前校验不误杀
    assert md._worker is not None  # noqa: SLF001


def test_ctp_config_accepts_exact_byte_limits() -> None:
    config = A.CtpConfig(
        broker_id="1" * 10,
        user_id="1" * 12,
        password="p" * 40,
        app_id="a" * 32,
        auth_code="a" * 16,
    )
    assert config.user_id == "1" * 12
    assert config.broker_id == "1" * 10
    config.validate("td")


class _DeadWorker:
    """已退出的 worker 替身（触发 supervisor 的退出分支）。"""

    exitcode = 1

    def is_alive(self) -> bool:
        return False


class _FakeQueueCtx:
    """只提供 Queue 的 spawn 上下文替身（不启动 resource tracker）。"""

    def Queue(self) -> queue.Queue[Any]:
        return queue.Queue()


async def test_trade_supervisor_stops_on_invalid_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """配置非法不是临时故障：supervisor 只尝试一次重建就停止，不无限循环。"""
    import multiprocessing

    monkeypatch.setattr(multiprocessing, "get_context", lambda _name: _FakeQueueCtx())
    config = _config(tmp_path)
    config.user_id = "1" * 13
    gateway = A.CtpTradeGateway(config, object())
    dead = _DeadWorker()
    gateway._worker = dead  # noqa: SLF001

    supervisor = asyncio.create_task(gateway._supervise())  # noqa: SLF001
    try:
        await asyncio.wait_for(supervisor, timeout=4)
    finally:
        if not supervisor.done():
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor

    assert gateway._stopping is True  # noqa: SLF001
    assert gateway._worker is dead  # noqa: SLF001
    assert gateway._restart_count == 1  # noqa: SLF001
