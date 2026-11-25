"""Wave S3-A：CTP worker 正式结算单查询内核（W3-01～04、14 相关）。

Fake openctp 模块，不依赖真实 CTP/DB：

- 3 包 GBK 按 bIsLast 顺序聚合，多字节字符跨包仍可无损解码；
- 请求字段 BrokerID/InvestorID/TradingDay 与 request_id 透传；
- 空内容 → EMPTY、坏字节/latin-1 不可逆 → DECODE_FAILED；
- >2 MiB / >20000 行 → TOO_LARGE 且不回传原文；
- ErrorID!=0 → QUERY_ERROR；
- 原文不写日志（只记分类/包数/字节数）。
"""

from __future__ import annotations

import base64
import logging
import queue
import sys
import threading
import types
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.trading.infrastructure.ctp import adapters as A
from futures_trading.trading.infrastructure.ctp import worker as W

_TEXT = (
    "日期 Date：20261103\n"
    "资金状况 Account Summary\n"
    "客户权益 Client Equity：             1000000.00\n"
    "可用资金 Fund Avail.：               900000.00\n"
    "持仓明细 Position Detail\n"
    "| 合约 | 买/卖 | 手数 | 开仓价 |\n"
    "| Instrument | B/S | Lots | Open Price |\n"
    "|rb2701|买|2|3044|\n"
    "SECRET_RAW_TOKEN\n"
)


class _FakeField:
    """CTP 字段对象替身（setattr 任意属性）。"""


class _FakeRspInfo:
    def __init__(self, error_id: int = 0, msg: str = "") -> None:
        self.ErrorID = error_id
        self.ErrorMsg = msg


class _FakeLogin:
    FrontID = 11
    SessionID = 22
    TradingDay = "20261103"


class _FakeSettlementInfo:
    def __init__(self, content: Any) -> None:
        self.Content = content


class _FakeTraderApi:
    """openctp CThostFtdcTraderApi 最小替身：登录链 + 结算单多包回调。"""

    instances: list[_FakeTraderApi] = []
    packets: list[Any] = []
    error: _FakeRspInfo | None = None
    # W3-01 相关：末包是否真的 bIsLast=True（False 用于验证“不产出”）。
    last_packet_final: bool = True

    def __init__(self, flow_dir: str) -> None:
        self.flow_dir = flow_dir
        self.spi: Any = None
        self.calls: list[tuple[str, Any, Any]] = []
        _FakeTraderApi.instances.append(self)

    @classmethod
    def CreateFtdcTraderApi(cls, flow_dir: str) -> _FakeTraderApi:
        return cls(flow_dir)

    def RegisterSpi(self, spi: Any) -> None:
        self.spi = spi

    def RegisterFront(self, addr: str) -> None:
        self.calls.append(("RegisterFront", addr, None))

    def SubscribePrivateTopic(self, _topic: int) -> None:
        return

    def SubscribePublicTopic(self, _topic: int) -> None:
        return

    def Init(self) -> None:
        self.spi.OnFrontConnected()

    def ReqAuthenticate(self, _field: Any, request_id: int) -> None:
        self.spi.OnRspAuthenticate(_FakeField(), _FakeRspInfo(0), request_id, True)

    def ReqUserLogin(self, _field: Any, request_id: int) -> None:
        self.spi.OnRspUserLogin(_FakeLogin(), _FakeRspInfo(0), request_id, True)

    def ReqSettlementInfoConfirm(self, _field: Any, request_id: int) -> None:
        self.spi.OnRspSettlementInfoConfirm(_FakeField(), _FakeRspInfo(0), request_id, True)

    def ReqQrySettlementInfo(self, field: Any, request_id: int) -> None:
        self.calls.append(("ReqQrySettlementInfo", field, request_id))
        if _FakeTraderApi.error is not None:
            self.spi.OnRspQrySettlementInfo(None, _FakeTraderApi.error, request_id, True)
            return
        packets = list(_FakeTraderApi.packets)
        if not packets:
            self.spi.OnRspQrySettlementInfo(None, _FakeRspInfo(0), request_id, True)
            return
        for index, content in enumerate(packets):
            is_last = index == len(packets) - 1 and _FakeTraderApi.last_packet_final
            self.spi.OnRspQrySettlementInfo(
                _FakeSettlementInfo(content),
                _FakeRspInfo(0),
                request_id,
                is_last,
            )

    def Release(self) -> None:
        return


def _install_fake_trader(monkeypatch: pytest.MonkeyPatch) -> None:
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


def _get(q: queue.Queue[dict[str, Any]], kind: str, timeout: float = 2.0) -> dict[str, Any]:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            item = q.get(timeout=0.05)
        except queue.Empty:
            continue
        if isinstance(item, dict) and item.get("type") == kind:
            return item
    raise AssertionError(f"未收到 {kind}")


def _run_settlement_query(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    *,
    packets: list[Any],
    error: _FakeRspInfo | None = None,
    trading_day: str = "20261103",
) -> tuple[dict[str, Any], _FakeField, int]:
    """登录后下发 query_settlement 并返回查询响应/请求 field。"""
    _install_fake_trader(monkeypatch)
    monkeypatch.setattr(_FakeTraderApi, "packets", packets)
    monkeypatch.setattr(_FakeTraderApi, "error", error)
    monkeypatch.setattr(_FakeTraderApi, "last_packet_final", True)
    _FakeTraderApi.instances.clear()
    monkeypatch.setattr(W, "_install_signal_handlers", lambda _stop: None)
    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    query_q: queue.Queue[dict[str, Any]] = queue.Queue()
    thread = threading.Thread(
        target=W._run_td,
        args=(q, cmd_q, _config(tmp_path)),
        kwargs={"lifetime": 0.5, "query_q": query_q},
        daemon=True,
    )
    thread.start()
    try:
        _get(q, W.READY)
        cmd_q.put(
            {
                "action": "query_settlement",
                "values": {
                    "BrokerID": "9999",
                    "InvestorID": "probe-user",
                    "AccountID": "acct",
                    "CurrencyID": "CNY",
                    "TradingDay": trading_day,
                    "request_id": 101,
                },
            }
        )
        response = _get(
            query_q,
            W.SETTLEMENT_INFO if error is None else W.QUERY_ERROR,
        )
        call = next(
            item
            for item in _FakeTraderApi.instances[-1].calls
            if item[0] == "ReqQrySettlementInfo"
        )
        return response, call[1], int(call[2])
    finally:
        thread.join(timeout=2.0)


def test_settlement_query_aggregates_three_gbk_packets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """W3-01：3 包按到达顺序拼接，跨包中文无损，request_id/TradingDay 透传。"""
    raw = _TEXT.encode("gbk")
    third = len(raw) // 3
    packets = [raw[:third], raw[third : third * 2], raw[third * 2 :]]
    response, field, request_id = _run_settlement_query(
        monkeypatch, tmp_path, packets=packets
    )

    assert response["status"] == "ok"
    assert response["packets"] == 3
    assert response["request_id"] == 101
    assert response["trading_day"] == "20261103"
    assert response["requested_trading_day"] == "20261103"
    assert base64.b64decode(response["raw_b64"]) == raw
    assert base64.b64decode(response["raw_b64"]).decode("gbk") == _TEXT
    # 请求字段写入预创建的 SWIG field
    assert field.BrokerID == "9999"
    assert field.InvestorID == "probe-user"
    assert field.AccountID == "acct"
    assert field.CurrencyID == "CNY"
    assert field.TradingDay == "20261103"
    assert request_id == 101


def test_settlement_query_empty_content_is_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """W3-02：ErrorID=0 + 全空白内容 → EMPTY，不回传原文。"""
    response, _field, _rid = _run_settlement_query(
        monkeypatch, tmp_path, packets=[b"", b"  \r\n\t"]
    )
    assert response["status"] == "empty"
    assert response["packets"] == 2
    assert "raw_b64" not in response


def test_settlement_query_bad_gbk_is_decode_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """W3-03：GBK 解码失败 → DECODE_FAILED，不回传原文。"""
    response, _field, _rid = _run_settlement_query(
        monkeypatch, tmp_path, packets=[b"\xff\xfe"]
    )
    assert response["status"] == "decode_failed"
    assert "raw_b64" not in response


def test_settlement_query_non_latin1_str_is_decode_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """W3-03：str 无法用 latin-1 还原字节 → DECODE_FAILED（不猜编码）。"""
    response, _field, _rid = _run_settlement_query(
        monkeypatch, tmp_path, packets=["€ 结算单"]
    )
    assert response["status"] == "decode_failed"
    assert "raw_b64" not in response


def test_settlement_query_over_two_mib_is_too_large(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """W3-04：拼接后 >2 MiB → TOO_LARGE，不传原文。"""
    response, _field, _rid = _run_settlement_query(
        monkeypatch, tmp_path, packets=[b"a" * (2 * 1024 * 1024 + 1)]
    )
    assert response["status"] == "too_large"
    assert "raw_b64" not in response


def test_settlement_query_over_line_limit_is_too_large(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """W3-04：拼接后 >20000 行 → TOO_LARGE，不传原文。"""
    response, _field, _rid = _run_settlement_query(
        monkeypatch, tmp_path, packets=[b"a\n" * 20001]
    )
    assert response["status"] == "too_large"
    assert "raw_b64" not in response


def test_settlement_query_error_id_is_query_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """柜台 ErrorID!=0 → QUERY_ERROR（不得当成空结果）。"""
    response, _field, _rid = _run_settlement_query(
        monkeypatch,
        tmp_path,
        packets=[],
        error=_FakeRspInfo(3, "invalid trading day"),
    )
    assert response["type"] == W.QUERY_ERROR
    assert response["error_id"] == 3
    assert response["request_id"] == 101


def test_settlement_query_raw_text_never_logged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """INV-S3-01/W3-14 相关：worker 日志只含分类/包数/字节数，不含原文。"""
    caplog.set_level(logging.INFO)
    packets = [_TEXT.encode("gbk")]
    response, _field, _rid = _run_settlement_query(
        monkeypatch, tmp_path, packets=packets
    )
    assert response["status"] == "ok"
    assert "SECRET_RAW_TOKEN" not in caplog.text
    assert "客户权益" not in caplog.text
    assert "结算单查询完成" in caplog.text


def test_adapter_query_settlement_consumes_worker_message() -> None:
    """父进程查询通道：SETTLEMENT_INFO 按 request_id 关联，TradingDay 下发。"""
    gateway = A.CtpTradeGateway(A.CtpConfig(), bus=None)
    gateway._worker = SimpleNamespace(is_alive=lambda: True)  # noqa: SLF001
    gateway._ready.set()  # noqa: SLF001
    gateway._cmd_queue = queue.Queue()  # noqa: SLF001
    gateway._query_queue = queue.Queue()  # noqa: SLF001
    gateway._query_queue.put(  # noqa: SLF001
        {
            "type": W.SETTLEMENT_INFO,
            "request_id": 1,
            "status": "ok",
            "packets": 2,
            "trading_day": "20261103",
            "requested_trading_day": "20261103",
            "raw_b64": base64.b64encode(b"x").decode("ascii"),
        }
    )

    result = gateway._query_settlement_sync("20261103", timeout=0.5)  # noqa: SLF001

    assert result["status"] == "ok"
    assert result["packets"] == 2
    command = gateway._cmd_queue.get_nowait()  # noqa: SLF001
    assert command["action"] == "query_settlement"
    assert command["values"]["TradingDay"] == "20261103"
    assert command["values"]["request_id"] == 1


def _start_query_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> tuple[queue.Queue[dict[str, Any]], queue.Queue[dict[str, Any]], queue.Queue[dict[str, Any]], threading.Thread]:
    _install_fake_trader(monkeypatch)
    _FakeTraderApi.instances.clear()
    monkeypatch.setattr(W, "_install_signal_handlers", lambda _stop: None)
    q: queue.Queue[dict[str, Any]] = queue.Queue()
    cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
    query_q: queue.Queue[dict[str, Any]] = queue.Queue()
    thread = threading.Thread(
        target=W._run_td,
        args=(q, cmd_q, _config(tmp_path)),
        kwargs={"lifetime": 0.6, "query_q": query_q},
        daemon=True,
    )
    thread.start()
    _get(q, W.READY)
    return q, cmd_q, query_q, thread


def _drain(queue_obj: queue.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        try:
            items.append(queue_obj.get_nowait())
        except queue.Empty:
            return items


def test_settlement_query_bislast_false_emits_nothing_and_is_purged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """bIsLast=False 不得产出 SETTLEMENT_INFO；超时半包按 TTL 清理。"""
    import time

    monkeypatch.setattr(_FakeTraderApi, "packets", [b"date:20261103"])
    monkeypatch.setattr(_FakeTraderApi, "error", None)
    monkeypatch.setattr(_FakeTraderApi, "last_packet_final", False)
    q, cmd_q, query_q, thread = _start_query_worker(monkeypatch, tmp_path)
    try:
        cmd_q.put(
            {
                "action": "query_settlement",
                "values": {
                    "BrokerID": "9999",
                    "InvestorID": "probe-user",
                    "TradingDay": "20261103",
                    "request_id": 202,
                },
            }
        )
        time.sleep(0.3)
        assert not [
            item
            for item in _drain(query_q)
            if item.get("type") == W.SETTLEMENT_INFO
        ]
        with W._SETTLEMENT_LOCK:  # noqa: SLF001
            assert 202 in W._SETTLEMENT_PACKETS
        cleared = W._purge_stale_settlement_requests(
            now=time.monotonic() + W._SETTLEMENT_PENDING_TTL_SECONDS + 1
        )
        assert cleared >= 1
        with W._SETTLEMENT_LOCK:  # noqa: SLF001
            assert 202 not in W._SETTLEMENT_PACKETS
            assert 202 not in W._SETTLEMENT_TARGET_DAYS
    finally:
        thread.join(timeout=2.0)


def test_settlement_query_rejects_non_yyyymmdd_without_killing_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """ISO/非法 TradingDay 第二道防线：拒绝该指令但 worker 仍可服务后续查询。"""
    monkeypatch.setattr(_FakeTraderApi, "packets", [b"date"])
    monkeypatch.setattr(_FakeTraderApi, "error", None)
    monkeypatch.setattr(_FakeTraderApi, "last_packet_final", True)
    q, cmd_q, query_q, thread = _start_query_worker(monkeypatch, tmp_path)
    try:
        cmd_q.put(
            {
                "action": "query_settlement",
                "values": {
                    "BrokerID": "9999",
                    "InvestorID": "probe-user",
                    "TradingDay": "2026-11-03",
                    "request_id": 301,
                },
            }
        )
        import time

        time.sleep(0.2)
        assert not [
            item
            for item in _drain(query_q)
            if item.get("type") in (W.SETTLEMENT_INFO, W.QUERY_ERROR)
        ]
        # worker 未退出：再发合法请求仍能得到结果。
        cmd_q.put(
            {
                "action": "query_settlement",
                "values": {
                    "BrokerID": "9999",
                    "InvestorID": "probe-user",
                    "TradingDay": "20261103",
                    "request_id": 302,
                },
            }
        )
        response = _get(query_q, W.SETTLEMENT_INFO)
        assert response["request_id"] == 302
    finally:
        thread.join(timeout=2.0)


def test_adapter_normalizes_trading_day_and_releases_lock() -> None:
    """DATE/ISO 在入口规范为 YYYYMMDD；超时后 `_query_lock` 必须释放。"""
    import time

    from futures_trading.common.errors import ValidationError

    gateway = A.CtpTradeGateway(A.CtpConfig(), bus=None)
    gateway._worker = SimpleNamespace(is_alive=lambda: True)  # noqa: SLF001
    gateway._ready.set()  # noqa: SLF001
    gateway._cmd_queue = queue.Queue()  # noqa: SLF001
    gateway._query_queue = queue.Queue()  # noqa: SLF001

    with pytest.raises(TimeoutError):
        gateway._query_settlement_sync("2026-11-03", timeout=0.05)  # noqa: SLF001
    command = gateway._cmd_queue.get_nowait()  # noqa: SLF001
    assert command["values"]["TradingDay"] == "20261103"
    assert A.SETTLEMENT_QUERY_TIMEOUT_SECONDS == 10.0

    # 第二次查询必须能立即获取锁（上一次超时已释放），而不是再等 30s。
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        gateway._query_settlement_sync("20261103", timeout=0.05)  # noqa: SLF001
    assert time.monotonic() - began < 1.0

    with pytest.raises(ValidationError, match="TradingDay"):
        gateway._query_settlement_sync("2026-13-01", timeout=0.05)  # noqa: SLF001
