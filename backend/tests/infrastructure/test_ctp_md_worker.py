"""F80-C1 md worker：动态订阅集合跨断线/重连保留。

约束：openctp 的 md worker 是独立子进程（SWIG 崩溃隔离），本测试用 Fake
``openctp_ctp.thostmduserapi`` 模块注入，不连真柜台。重点验证：
- 登录后按当前集合全量订阅；
- 动态 subscribe/unsubscribe 更新集合；
- 断线只清登录态、不清需求；重连按集合全量重订（动态合约不能丢）。
"""

from __future__ import annotations

import queue
import sys
import threading
import time
import types
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.trading.infrastructure.ctp import worker as W


class _FakeMdSpi:
    """openctp CThostFtdcMdSpi 基类替身。"""


class _FakeLogin:
    TradingDay = "20261113"


class _FakeMdApi:
    instances: list[_FakeMdApi] = []

    def __init__(self, flow_dir: str) -> None:
        self.flow_dir = flow_dir
        self.spi: Any = None
        self.subscribe_calls: list[list[str]] = []
        self.unsubscribe_calls: list[list[str]] = []
        self.released = False
        _FakeMdApi.instances.append(self)

    @classmethod
    def CreateFtdcMdApi(cls, flow_dir: str) -> _FakeMdApi:
        return cls(flow_dir)

    def RegisterSpi(self, spi: Any) -> None:
        self.spi = spi

    def RegisterFront(self, _addr: str) -> None:
        return

    def Init(self) -> None:
        self.spi.OnFrontConnected()

    def ReqUserLogin(self, _field: Any, request_id: int) -> None:
        self.spi.OnRspUserLogin(_FakeLogin(), None, request_id, True)

    def SubscribeMarketData(self, codes: list[bytes], count: int) -> None:
        self.subscribe_calls.append([code.decode("utf-8") for code in codes[:count]])

    def UnSubscribeMarketData(self, codes: list[bytes], count: int) -> None:
        self.unsubscribe_calls.append([code.decode("utf-8") for code in codes[:count]])

    def Release(self) -> None:
        self.released = True


def _config(tmp_path: Any) -> Any:
    return SimpleNamespace(
        broker_id="9999",
        user_id="test",
        password="secret",
        md_front="tcp://127.0.0.1:1",
        flow_dir=str(tmp_path),
    )


def _install_fake_md(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("openctp_ctp.thostmduserapi")
    module.CThostFtdcMdApi = _FakeMdApi
    module.CThostFtdcMdSpi = _FakeMdSpi
    module.CThostFtdcReqUserLoginField = SimpleNamespace
    package = types.ModuleType("openctp_ctp")
    package.thostmduserapi = module
    monkeypatch.setitem(sys.modules, "openctp_ctp", package)
    monkeypatch.setitem(sys.modules, "openctp_ctp.thostmduserapi", module)
    # _run_md 在线程里跑；signal.signal 只能主线程调用，替换为 no-op。
    monkeypatch.setattr(W, "_install_signal_handlers", lambda _stop: None)
    _FakeMdApi.instances.clear()


def _wait_for(predicate: Any, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("等待超时")


def _start(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    contracts: list[str],
) -> tuple[queue.Queue[dict[str, Any]], queue.Queue[dict[str, Any]], _FakeMdApi]:
    _install_fake_md(monkeypatch)
    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    thread = threading.Thread(
        target=W._run_md,
        args=(q, cmd_q, _config(tmp_path), contracts, 5.0),
        daemon=True,
    )
    thread.start()
    _wait_for(lambda: bool(_FakeMdApi.instances))
    api = _FakeMdApi.instances[-1]
    _wait_for(lambda: bool(api.subscribe_calls))
    return q, cmd_q, api


def test_md_worker_subscribes_initial_contracts(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _q, _cmd_q, api = _start(monkeypatch, tmp_path, ["rb2701"])

    assert api.subscribe_calls == [["rb2701"]]


def test_md_worker_dynamic_subscribe_and_unsubscribe(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _q, cmd_q, api = _start(monkeypatch, tmp_path, ["rb2701"])

    cmd_q.put({"action": "subscribe", "contracts": ["ag2701"]})
    _wait_for(lambda: len(api.subscribe_calls) >= 2)
    assert api.subscribe_calls[-1] == ["ag2701"]

    cmd_q.put({"action": "unsubscribe", "contracts": ["ag2701"]})
    _wait_for(lambda: len(api.unsubscribe_calls) >= 1)
    assert api.unsubscribe_calls[-1] == ["ag2701"]


def test_md_worker_resubscribes_full_set_after_reconnect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """断线保留需求；重连按集合全量重订，动态合约不能丢。"""
    _q, cmd_q, api = _start(monkeypatch, tmp_path, ["rb2701"])

    cmd_q.put({"action": "subscribe", "contracts": ["ag2701"]})
    _wait_for(lambda: len(api.subscribe_calls) >= 2)

    api.spi.OnFrontDisconnected(4097)
    # 断线期间新增需求：worker 主循环暂停处理，但需求不能丢（cmd 排队）。
    cmd_q.put({"action": "subscribe", "contracts": ["cu2701"]})
    api.spi.OnFrontConnected()  # 重连 → 先按既有集合 {rb2701, ag2701} 全量重订

    _wait_for(lambda: any("cu2701" in call for call in api.subscribe_calls))
    reconnect_calls = [call for call in api.subscribe_calls if "rb2701" in call]
    assert len(reconnect_calls) >= 2
    assert sorted(reconnect_calls[-1]) == ["ag2701", "rb2701"]


def test_md_worker_reconnect_does_not_resubscribe_removed_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """退订后集合移除；重连不得把已退订合约重新订回来。"""
    _q, cmd_q, api = _start(monkeypatch, tmp_path, ["rb2701"])

    cmd_q.put({"action": "subscribe", "contracts": ["ag2701"]})
    _wait_for(lambda: len(api.subscribe_calls) >= 2)
    cmd_q.put({"action": "unsubscribe", "contracts": ["ag2701"]})
    _wait_for(lambda: len(api.unsubscribe_calls) >= 1)

    api.spi.OnFrontDisconnected(4097)
    api.spi.OnFrontConnected()

    _wait_for(lambda: len(api.subscribe_calls) >= 3)
    assert api.subscribe_calls[-1] == ["rb2701"]
