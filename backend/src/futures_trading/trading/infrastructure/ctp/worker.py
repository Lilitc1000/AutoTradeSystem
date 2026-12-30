"""CTP worker 子进程：只跑 CTP so + SWIG（裸 Python、禁 GC、无 asyncio）。

为什么独立进程（vnpy 架构）：
- 历史：openctp 6.7.11 的 SWIG 与 Python GC 交互会偶发 segfault（M2-d gdb
  实锤，夜盘实测崩率 ~50%）——崩溃发生在 C++ 扩展侧，同进程会带走整个
  worker（聚合状态、Redis 连接、心跳全丢）。
- 隔离后：worker 崩了父进程（md_gateway）重启它即可，父侧业务状态无感。
- 2026-11 镜像降到 Python 3.12 后 -11 未再复现（SimNow 6/6、TTS 3/3）；
  拆进程继续保留作为 C++ 故障隔离 + worker_lifetime 内存重置，不是 3.13
  的临时绕行。

约束（均实证，勿改）：
1. gc.disable()——SWIG + GC 竞争是崩因；
2. **SWIG field 对象必须在主线程预创建**（回调线程内构造会 segfault，
   夜盘 21:19 faulthandler 实锤）；
3. 订阅用 list[bytes]（openctp char*[] typemap）；
4. spawn 上下文（fork 会继承 C++ 扩展状态，更危险）。
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from queue import Empty
from typing import Any

from .field_limits import validate_ctp_config

logger = logging.getLogger(__name__)

# 队列消息类型
#
# 实时回报走 ``q``（ORDER/TRADE/READY/DISCONNECTED），查询响应走独立的
# ``query_q``。两类消息不得混在同一队列：父进程的消费协程会把
# 实时队列里的查询响应取走，导致 ``position_snapshot`` 等不到 POSITION。
READY = "ready"
TICK = "tick"
DISCONNECTED = "disconnected"
ORDER = "order"  # 委托回报（子→父）
TRADE = "trade"  # 成交回报（子→父）
ACCOUNT = "account"  # 资金快照（子→父，查询响应）
ACCOUNT_DONE = "account_done"
POSITION = "position"  # 持仓快照（子→父，查询响应）
POSITION_DONE = "position_done"
ORDER_SNAPSHOT = "order_snapshot"
ORDER_SNAPSHOT_DONE = "order_snapshot_done"
INSTRUMENT_SNAPSHOT = "instrument_snapshot"
INSTRUMENT_SNAPSHOT_DONE = "instrument_snapshot_done"
TRADE_SNAPSHOT = "trade_snapshot"
TRADE_SNAPSHOT_DONE = "trade_snapshot_done"
QUERY_ERROR = "query_error"  # 柜台查询错误（后续会扩展错误码语义）
# 正式结算单查询响应（子→父，查询响应通道）。Content 为多包 GBK 原文，
# worker 先按到达顺序拼接 bytes，bIsLast 才发一条消息；raw_b64 仅网关卡
# 结果通道短 TTL 中转，不落日志/不落库。
SETTLEMENT_INFO = "settlement_info"
ORDER_ERROR = "order_error"  # 报单被柜台拒绝/错误回报（含 OnRspOrderInsert/OnErrRtnOrderInsert）
ACTION_ERROR = "action_error"  # 撤单错误回报（OnRspOrderAction/OnErrRtnOrderAction）
# 行情动态订阅/退订结果（子→父）。父进程据此更新 md:ctp:subs 与
# capability；柜台明确拒绝订阅 ≠ 暂时没有 tick，必须分开记录。
SUBSCRIBE_RESULT = "subscribe_result"
UNSUBSCRIBE_RESULT = "unsubscribe_result"
# F-114：认证/登录失败或就绪超时。worker 上报后主动退出，由父进程监督
# 协程重建 worker（不能只 return 让会话僵死）。
AUTH_ERROR = "auth_error"

# F-114：从启动/断线起算，认证→登录→结算单确认未在这个时间内完成即重建。
# 4097（非服务窗口）断线后 CTP 可能不再给任何回调（318 事件），必须有兜底。
_TD_READY_TIMEOUT = 30.0
_WATCHDOG_POLL = 0.5

# 结算单原文上限必须与 application.settlement.sections 保持一致
# （2 MiB / 20000 行）。worker 不 import application（避免把 SQLAlchemy 等
# 重依赖带进子进程），故在此保留同值常量；超限直接 TOO_LARGE，不传原文。
_SETTLEMENT_MAX_BYTES = 2 * 1024 * 1024
_SETTLEMENT_MAX_LINES = 20000

# request_id -> 已到达包的原始 bytes（str 时为 latin-1 还原结果；还原失败
# 用 None 标记）。与订单主循环共享进程但不阻塞：主循环只在收到 bIsLast
# 后由 CTP 回调线程写入 query_q。
_SETTLEMENT_PACKETS: dict[int, list[bytes | None]] = {}
# request_id -> 父进程请求的目标交易日（空=柜台最近结算单，仅诊断用）。
_SETTLEMENT_TARGET_DAYS: dict[int, str] = {}
# request_id -> 发起时刻（monotonic）；柜台永不回调 bIsLast 时按 TTL 清理，
# 否则查询风暴/lifetime 长的 worker 会无限累积半包 bytes。
_SETTLEMENT_STARTED_AT: dict[int, float] = {}
_SETTLEMENT_PENDING_TTL_SECONDS = 90.0
_SETTLEMENT_LOCK = threading.Lock()


def _purge_stale_settlement_requests(now: float | None = None) -> int:
    """清理超时未回调的结算单请求（只清内存，不影响其它查询）。

    ``OnRspQrySettlementInfo`` 迟迟不来的请求由父进程查询超时兜底；worker
    侧必须在 TTL 后释放半包 bytes 与目标日，避免长时间运行后内存上涨。
    """
    moment = time.monotonic() if now is None else now
    with _SETTLEMENT_LOCK:
        stale = [
            rid for rid, started in _SETTLEMENT_STARTED_AT.items() if moment - started > _SETTLEMENT_PENDING_TTL_SECONDS
        ]
        for rid in stale:
            _SETTLEMENT_PACKETS.pop(rid, None)
            _SETTLEMENT_TARGET_DAYS.pop(rid, None)
            _SETTLEMENT_STARTED_AT.pop(rid, None)
    if stale:
        logger.warning(
            "[ctp-worker-td] 清理超时结算单查询（未收到 bIsLast）request_ids=%s",
            stale,
        )
    return len(stale)


def _settlement_content_bytes(content: Any) -> bytes | None:
    """Content → 原始 bytes；str 时用 latin-1 可逆还原。

    openctp/SWIG 可能把 char* Content 暴露为 str（按 latin-1 解码）；直接
    ``encode('utf-8')`` 会破坏 GBK 字节。latin-1 不可逆说明内容不是字节串，
    返回 None 由调用方归为 DECODE_FAILED（不猜测编码）。
    """
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    if isinstance(content, str):
        try:
            return content.encode("latin-1")
        except UnicodeEncodeError:
            return None
    return b""


def _classify_settlement(raw: bytes) -> tuple[str, str | None]:
    """聚合后的原文分类：ok/empty/too_large/decode_failed。"""
    if not raw.strip():
        return "empty", None
    if len(raw) > _SETTLEMENT_MAX_BYTES:
        return "too_large", None
    try:
        text = raw.decode("gbk", errors="strict")
    except UnicodeDecodeError:
        return "decode_failed", None
    if not text.strip():
        return "empty", None
    if len(text.splitlines()) > _SETTLEMENT_MAX_LINES:
        return "too_large", None
    return "ok", text


_FIELDS = (
    "InstrumentID",
    "TradingDay",
    "UpdateTime",
    "UpdateMillisec",
    "LastPrice",
    "Volume",
    "OpenInterest",
    # 昨结算/昨收/当日 OHLC/均价是 LIVE 执行与涨跌幅的必需字段。
    # 缺这些字段时 mapping 只能得到 None，导致“CTP 有快照但无基准”的假象。
    "PreSettlementPrice",
    "PreClosePrice",
    "OpenPrice",
    "HighestPrice",
    "LowestPrice",
    "AveragePrice",
    "BidPrice1",
    "BidPrice2",
    "BidPrice3",
    "BidPrice4",
    "BidPrice5",
    "AskPrice1",
    "AskPrice2",
    "AskPrice3",
    "AskPrice4",
    "AskPrice5",
    "BidVolume1",
    "BidVolume2",
    "BidVolume3",
    "BidVolume4",
    "BidVolume5",
    "AskVolume1",
    "AskVolume2",
    "AskVolume3",
    "AskVolume4",
    "AskVolume5",
    "Turnover",
)


def _snapshot(field: Any, fields: tuple[str, ...] = _FIELDS) -> dict[str, Any]:
    """行情/回报字段 → 纯 Python 字典（可 pickle，供跨进程队列传输）。

    显式取值而非通用反射：通用转换会带回 SwigPyObject（无法 pickle）。
    field 允许为 None（如 OnRspError 没有关联请求字段），返回空快照而不是崩溃。
    """
    out: dict[str, Any] = {}
    if field is None:
        return out
    for name in fields:
        value = getattr(field, name, None)
        if value is None:
            continue
        out[name] = int(value) if name in ("UpdateMillisec",) else str(value)
    return out


_INSTRUMENT_FIELDS = (
    "InstrumentID",
    "ExchangeID",
    "ProductID",
    "ProductClass",
    "InstrumentName",
    "OpenDate",
    "ExpireDate",
    "InstLifePhase",
    "IsTrading",
    "PriceTick",
    "VolumeMultiple",
    "MaxLimitOrderVolume",
    "MinLimitOrderVolume",
    "LongMarginRatio",
    "ShortMarginRatio",
)


_ORDER_FIELDS = (
    "OrderRef",
    "InstrumentID",
    "OrderStatus",
    "OrderSubmitStatus",
    "StatusMsg",
    "VolumeTotalOriginal",
    "VolumeTraded",
    "Direction",
    "CombOffsetFlag",
    "LimitPrice",
    "FrontID",
    "SessionID",
    # 业务键回填必须能校验报单时间，缺这两个字段会让时间校验恒真，
    # 新外部订单可能误占用多日前的历史 FILLED 行。
    "InsertTime",
    "TradingDay",
)
_TRADE_FIELDS = (
    "OrderRef",
    "InstrumentID",
    "TradeID",
    "Volume",
    "Price",
    "Direction",
    "OffsetFlag",
    "TradeDate",
    "TradeTime",
    # 运行态确认 CThostFtdcTradeField 没有 Commission 属性，不能在此
    # 裁剪（getattr 只能得到 None，反而制造“字段存在但为空”的假象）。
    # 逐笔手续费不可得，mapping 按“缺失”标记，汇总口径走结算单。
)
_ORDER_INPUT_FIELDS = (
    "OrderRef",
    "InstrumentID",
    "Direction",
    "CombOffsetFlag",
    "LimitPrice",
    "VolumeTotalOriginal",
    "RequestID",
    # B-009 诊断：TTS 1009 无法仅凭 OrderRef/合约定位问题，错误快照必须
    # 同时带交易所/报单类型/开平条件等实际提交字段（只扩快照，不改发单）。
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
)
_ACTION_FIELDS = (
    "OrderRef",
    "InstrumentID",
    "FrontID",
    "SessionID",
    "OrderActionRef",
    "ActionFlag",
    "RequestID",
)
# TradingDay：柜台当前交易日，成交对账口径的唯一权威来源（见 P0 修复）。
_ACCOUNT_FIELDS = (
    "TradingDay",
    "Available",
    "Balance",
    "CurrMargin",
    "PositionProfit",
    "CloseProfit",
)
_POSITION_FIELDS = (
    "InstrumentID",
    "PosiDirection",
    "Position",
    "YdPosition",
    "TodayPosition",
    "PositionCost",
    "UseMargin",
    # §7.5：逐持仓浮动盈亏是持仓表浮盈浮亏的柜台权威值；缺失时
    # 由 API 用快照均价 + 后端行情计算并标 DERIVED（不得前端本地计算）。
    "PositionProfit",
)


def _assign(field: Any, values: dict[str, Any]) -> None:
    """把指令字段写入预创建的 SWIG field（回调/指令线程内不构造新对象）。"""
    for key, value in values.items():
        setattr(field, key, value)


def _handle_cmd(
    api: Any,
    cmd: dict[str, Any],
    order_field: Any,
    action_field: Any,
    acct_field: Any,
    pos_field: Any,
    qry_order_field: Any,
    qry_trade_field: Any,
    qry_settlement_field: Any = None,
    qry_instrument_field: Any = None,
) -> None:
    """执行父进程下发的指令（submit/cancel/query_*）。

    查询指令允许父进程指定 ``request_id``：父进程据此只接收本次查询的
    响应（不同查询并发/超时迟到时不会串结果）。
    """
    state = _CMD_STATE
    action = cmd.get("action")
    values = cmd.get("values") or {}
    # 查询 request_id 只在 values 里（父进程按它过滤响应）。
    requested = int(values.get("request_id") or 0)
    if requested > 0:
        state["req_id"] = requested
    else:
        state["req_id"] += 1
    if action == "submit":
        _assign(order_field, values)
        logger.info("[ctp-worker-td] 发单 %s", values.get("InstrumentID"))
        api.ReqOrderInsert(order_field, state["req_id"])
    elif action == "cancel":
        _assign(action_field, values)
        api.ReqOrderAction(action_field, state["req_id"])
    elif action == "query_account":
        api.ReqQryTradingAccount(acct_field, state["req_id"])
    elif action == "query_position":
        api.ReqQryInvestorPosition(pos_field, state["req_id"])
    elif action == "query_order":
        api.ReqQryOrder(qry_order_field, state["req_id"])
    elif action == "query_trade":
        api.ReqQryTrade(qry_trade_field, state["req_id"])
    elif action == "query_instruments":
        if qry_instrument_field is None:
            raise RuntimeError("缺少合约查询 field（worker 未初始化）")
        api.ReqQryInstrument(qry_instrument_field, state["req_id"])
    elif action == "query_settlement":
        # 只读正式结算单查询。TradingDay 为空=柜台最近一份；
        # 父进程（trade_gateway 只读通道）负责按 job 目标日校验内容日期。
        if qry_settlement_field is None:
            raise RuntimeError("缺少结算单查询 field（worker 未初始化）")
        # TradingDay 必须固定 YYYYMMDD（char[9]）。父进程已规范化，
        # 此处第二道防线只拒绝非法值，不抛异常（避免杀死交易 worker）。
        trading_day = str(values.get("TradingDay") or "")
        if trading_day and (len(trading_day) != 8 or not trading_day.isdigit()):
            logger.error("[ctp-worker-td] 拒绝结算单查询：TradingDay 必须为 YYYYMMDD")
            return
        # 字段对象跨查询复用：AccountID/CurrencyID/TradingDay 必须显式
        # 置空（空=柜台最近一份），避免上一次查询的目标日残留。
        for key in ("AccountID", "CurrencyID", "TradingDay"):
            setattr(qry_settlement_field, key, str(values.get(key) or ""))
        for key in ("BrokerID", "InvestorID"):
            value = values.get(key)
            if value not in (None, ""):
                setattr(qry_settlement_field, key, value)
        with _SETTLEMENT_LOCK:
            _SETTLEMENT_PACKETS[state["req_id"]] = []
            _SETTLEMENT_TARGET_DAYS[state["req_id"]] = trading_day
            _SETTLEMENT_STARTED_AT[state["req_id"]] = time.monotonic()
        logger.info(
            "[ctp-worker-td] 发起结算单查询 request_id=%s trading_day=%s",
            state["req_id"],
            values.get("TradingDay") or "<最近>",
        )
        api.ReqQrySettlementInfo(qry_settlement_field, state["req_id"])


_CMD_STATE: dict[str, Any] = {"req_id": 0}


def _clean_flow(config: Any, name: str) -> str:
    """清残留 flow 目录后重建：崩溃/被杀留下的 session 文件会让
    CTP CreateFtdcXxxApi/Init 挂起（实踩：日盘复现 worker 无任何输出）。"""
    import os
    import shutil

    path = os.path.join(config.flow_dir, name)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    return path


def _run_td(q: Any, cmd_q: Any, config: Any, lifetime: float | None, query_q: Any) -> None:
    """交易子进程：认证 → 登录 → 结算单确认 → 指令循环。

    q：实时回报队列（ORDER/TRADE/READY/DISCONNECTED）
    query_q：查询响应队列（POSITION/ACCOUNT/ORDER_SNAPSHOT/TRADE_SNAPSHOT/
    *_DONE/QUERY_ERROR）；必须独立于 q，不与实时回报混在同一队列。
    """
    query_target = query_q

    def _request_id(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _put_query_error(pRspInfo: Any, nRequestID: int) -> bool:
        """柜台查询错误：回传父进程，避免被当成“空结果”。"""
        if pRspInfo is None or int(getattr(pRspInfo, "ErrorID", 0) or 0) == 0:
            return False
        query_target.put(
            {
                "type": QUERY_ERROR,
                "request_id": _request_id(nRequestID),
                "error_id": int(getattr(pRspInfo, "ErrorID", 0) or 0),
                "error_msg": str(getattr(pRspInfo, "ErrorMsg", "") or ""),
            }
        )
        return True

    def _put_reject(kind: str, field: Any, fields: tuple[str, ...], pRspInfo: Any, source: str) -> None:
        """报单/撤单错误回报：带字段快照 + 错误码入实时队列，父进程落投影。"""
        if pRspInfo is None or int(getattr(pRspInfo, "ErrorID", 0) or 0) == 0:
            return
        q.put(
            {
                "type": kind,
                "source": source,
                "data": _snapshot(field, fields),
                "error_id": int(getattr(pRspInfo, "ErrorID", 0) or 0),
                "error_msg": str(getattr(pRspInfo, "ErrorMsg", "") or ""),
            }
        )

    from openctp_ctp.thosttraderapi import (
        CThostFtdcInputOrderActionField,
        CThostFtdcInputOrderField,
        CThostFtdcQryInstrumentField,
        CThostFtdcQryInvestorPositionField,
        CThostFtdcQryOrderField,
        CThostFtdcQrySettlementInfoField,
        CThostFtdcQryTradeField,
        CThostFtdcQryTradingAccountField,
        CThostFtdcReqAuthenticateField,
        CThostFtdcReqUserLoginField,
        CThostFtdcSettlementInfoConfirmField,
        CThostFtdcTraderApi,
        CThostFtdcTraderSpi,
    )

    # 约束 2：全部预创建（回调线程内构造 SWIG 对象会 segfault）
    auth_field = CThostFtdcReqAuthenticateField()
    auth_field.BrokerID = config.broker_id
    auth_field.UserID = config.user_id
    auth_field.AppID = config.app_id
    auth_field.AuthCode = config.auth_code
    login_field = CThostFtdcReqUserLoginField()
    login_field.BrokerID = config.broker_id
    login_field.UserID = config.user_id
    login_field.Password = config.password
    confirm_field = CThostFtdcSettlementInfoConfirmField()
    confirm_field.BrokerID = config.broker_id
    confirm_field.InvestorID = config.user_id
    order_field = CThostFtdcInputOrderField()
    action_field = CThostFtdcInputOrderActionField()
    acct_field = CThostFtdcQryTradingAccountField()
    acct_field.BrokerID = config.broker_id
    acct_field.InvestorID = config.user_id
    pos_field = CThostFtdcQryInvestorPositionField()
    pos_field.BrokerID = config.broker_id
    pos_field.InvestorID = config.user_id
    qry_order_field = CThostFtdcQryOrderField()
    qry_order_field.BrokerID = config.broker_id
    qry_order_field.InvestorID = config.user_id
    qry_trade_field = CThostFtdcQryTradeField()
    qry_trade_field.BrokerID = config.broker_id
    qry_trade_field.InvestorID = config.user_id
    qry_settlement_field = CThostFtdcQrySettlementInfoField()
    qry_settlement_field.BrokerID = config.broker_id
    qry_settlement_field.InvestorID = config.user_id
    # 全量合约主数据查询：空 InstrumentID/ExchangeID/ProductID = 所有合约。
    qry_instrument_field = CThostFtdcQryInstrumentField()

    api: Any = None

    # F-114：stop/ready_event 必须在 api.Init() 之前创建——认证回调可能
    # 在 Init 内同步触发（失败即置 stop，主循环随即优雅退出）。
    stop = threading.Event()
    ready_event = threading.Event()
    # 认证链路状态锁：保证 AUTH_ERROR 与 READY 的入队顺序确定——一旦
    # _abort 置了 stop，之后到达的结算单确认不得再制造 READY 假就绪。
    state_lock = threading.Lock()

    def _abort(source: str, error_id: int, error_msg: str) -> None:
        """认证链失败/超时：上报父进程并置停止标志，绝不只 return。

        只 return 会让 worker 存活但会话不可用，父进程既看不到退出也不
        重建；318 事件即此形态（epoch 冻结、上层 30s resync 1377 次）。
        """
        with state_lock:
            if stop.is_set():
                return
            ready_event.clear()
            q.put(
                {
                    "type": AUTH_ERROR,
                    "source": source,
                    "error_id": int(error_id),
                    "error_msg": str(error_msg or ""),
                }
            )
            stop.set()
        logger.error(
            "[ctp-worker-td] %s 错误 error_id=%s: %s，主动退出等待父进程重建 worker",
            source,
            error_id,
            error_msg or "-",
        )

    def _watchdog() -> None:
        """就绪超时兜底：断线后无回调 / 认证响应丢失时退出等重建。

        以 ready_event 为界计时：READY 后清零，OnFrontDisconnected 清位后
        重新计时（非服务窗口恢复后最多一个超时周期即触发重建）。
        """
        not_ready_since: float | None = time.monotonic()
        while not stop.wait(_WATCHDOG_POLL):
            if ready_event.is_set():
                not_ready_since = None
                continue
            now = time.monotonic()
            if not_ready_since is None:
                not_ready_since = now
            elif now - not_ready_since >= _TD_READY_TIMEOUT:
                _abort(
                    "ready_timeout",
                    0,
                    f"{_TD_READY_TIMEOUT:.0f}s 内未完成认证/登录/结算单确认",
                )
                return

    class _TdSpi(CThostFtdcTraderSpi):
        def OnFrontConnected(self) -> None:
            logger.info("[ctp-worker-td] 前置连接成功 %s", config.trade_front)
            api.ReqAuthenticate(auth_field, 1)

        def OnRspAuthenticate(self, _pAuth: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            if pRspInfo is not None and pRspInfo.ErrorID != 0:
                _abort("OnRspAuthenticate", int(pRspInfo.ErrorID), str(pRspInfo.ErrorMsg))
                return
            logger.info("[ctp-worker-td] 认证成功（看穿式）")
            api.ReqUserLogin(login_field, 2)

        def OnRspUserLogin(self, pLogin: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            if pRspInfo is not None and pRspInfo.ErrorID != 0:
                _abort("OnRspUserLogin", int(pRspInfo.ErrorID), str(pRspInfo.ErrorMsg))
                return
            _CMD_STATE["front_id"] = int(getattr(pLogin, "FrontID", 0))
            _CMD_STATE["session_id"] = int(getattr(pLogin, "SessionID", 0))
            # 柜台当前交易日（归属日回退口径），随结算单响应透传。
            _CMD_STATE["trading_day"] = str(getattr(pLogin, "TradingDay", "") or "")
            logger.info("[ctp-worker-td] 登录成功 TradingDay=%s", getattr(pLogin, "TradingDay", "?"))
            api.ReqSettlementInfoConfirm(confirm_field, 3)

        def OnRspSettlementInfoConfirm(self, _pConfirm: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            if pRspInfo is not None and pRspInfo.ErrorID != 0:
                logger.error("[ctp-worker-td] 结算单确认失败 %s: %s", pRspInfo.ErrorID, pRspInfo.ErrorMsg)
                return
            logger.info("[ctp-worker-td] 结算单已确认")
            with state_lock:
                # F-114：_abort 已经上报失败（如 watchdog 超时）时，迟到的
                # 结算单确认绝不能再发 READY，否则父进程会先收 AUTH_ERROR
                # 再收到“假就绪”（worker 正在退出）。
                if stop.is_set():
                    logger.warning("[ctp-worker-td] 结算单确认迟到（会话已放弃），不发送 READY")
                    return
                q.put(
                    {
                        "type": READY,
                        "front_id": _CMD_STATE["front_id"],
                        "session_id": _CMD_STATE["session_id"],
                    }
                )
                ready_event.set()

        def OnRtnOrder(self, pOrder: Any) -> None:
            q.put({"type": ORDER, "data": _snapshot(pOrder, _ORDER_FIELDS)})

        def OnRtnTrade(self, pTrade: Any) -> None:
            q.put({"type": TRADE, "data": _snapshot(pTrade, _TRADE_FIELDS)})

        def OnRspOrderInsert(self, pInputOrder: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            """报单即时拒单：柜台同步错误只走此回调，不能静默丢弃。"""
            _put_reject(ORDER_ERROR, pInputOrder, _ORDER_INPUT_FIELDS, pRspInfo, "OnRspOrderInsert")

        def OnErrRtnOrderInsert(self, pInputOrder: Any, pRspInfo: Any) -> None:
            _put_reject(ORDER_ERROR, pInputOrder, _ORDER_INPUT_FIELDS, pRspInfo, "OnErrRtnOrderInsert")

        def OnRspOrderAction(self, pInputOrderAction: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            """撤单请求响应；有错误时告警并落订单投影，不能静默。"""
            _put_reject(ACTION_ERROR, pInputOrderAction, _ACTION_FIELDS, pRspInfo, "OnRspOrderAction")

        def OnErrRtnOrderAction(self, pOrderAction: Any, pRspInfo: Any) -> None:
            _put_reject(ACTION_ERROR, pOrderAction, _ACTION_FIELDS, pRspInfo, "OnErrRtnOrderAction")

        def OnRspError(self, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            """通用错误响应：CTP 在请求参数非法等场景只走此回调，不得静默丢弃。

            B-009 诊断：把来源与错误码写入既有 order_error 通道。该回调没有
            关联请求字段（field=None），父进程按 OrderRef 匹配不到订单时只告警，
            不会推动订单状态机。pRspInfo 缺失/ErrorID=0 时无可传递信息，记 warning。
            """
            error_id = int(getattr(pRspInfo, "ErrorID", 0) or 0)
            if pRspInfo is None or error_id == 0:
                logger.warning("[ctp-worker-td] OnRspError 无错误码 request_id=%s", nRequestID)
                return
            _put_reject(ORDER_ERROR, None, _ORDER_INPUT_FIELDS, pRspInfo, "OnRspError")

        def OnRspQryTradingAccount(self, pAccount: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            if _put_query_error(pRspInfo, nRequestID):
                return
            if pAccount is not None:
                query_target.put(
                    {
                        "type": ACCOUNT,
                        "request_id": _request_id(nRequestID),
                        "data": _snapshot(pAccount, _ACCOUNT_FIELDS),
                    }
                )
            if bIsLast:
                query_target.put({"type": ACCOUNT_DONE, "request_id": _request_id(nRequestID)})

        def OnRspQryOrder(self, pOrder: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            """对账回报：查询响应走独立队列，由父进程应用到订单投影。"""
            if _put_query_error(pRspInfo, nRequestID):
                return
            if pOrder is not None:
                query_target.put(
                    {
                        "type": ORDER_SNAPSHOT,
                        "request_id": _request_id(nRequestID),
                        "data": _snapshot(pOrder, _ORDER_FIELDS),
                    }
                )
            if bIsLast:
                query_target.put({"type": ORDER_SNAPSHOT_DONE, "request_id": _request_id(nRequestID)})

        def OnRspQryTrade(self, pTrade: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            if _put_query_error(pRspInfo, nRequestID):
                return
            if pTrade is not None:
                query_target.put(
                    {
                        "type": TRADE_SNAPSHOT,
                        "request_id": _request_id(nRequestID),
                        "data": _snapshot(pTrade, _TRADE_FIELDS),
                    }
                )
            if bIsLast:
                query_target.put({"type": TRADE_SNAPSHOT_DONE, "request_id": _request_id(nRequestID)})

        def OnRspQryInstrument(self, pInstrument: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            """合约主数据查询：逐条回传快照，bIsLast 发完成标记（独立 query_q）。"""
            if _put_query_error(pRspInfo, nRequestID):
                return
            if pInstrument is not None:
                query_target.put(
                    {
                        "type": INSTRUMENT_SNAPSHOT,
                        "request_id": _request_id(nRequestID),
                        "data": _snapshot(pInstrument, _INSTRUMENT_FIELDS),
                    }
                )
            if bIsLast:
                query_target.put({"type": INSTRUMENT_SNAPSHOT_DONE, "request_id": _request_id(nRequestID)})

        def OnRspQryInvestorPosition(self, pPosition: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            if _put_query_error(pRspInfo, nRequestID):
                return
            if pPosition is not None:
                query_target.put(
                    {
                        "type": POSITION,
                        "request_id": _request_id(nRequestID),
                        "data": _snapshot(pPosition, _POSITION_FIELDS),
                    }
                )
            if bIsLast:
                query_target.put({"type": POSITION_DONE, "request_id": _request_id(nRequestID)})

        def OnRspQrySettlementInfo(
            self,
            pSettlementInfo: Any,
            pRspInfo: Any,
            nRequestID: int,
            bIsLast: bool,
        ) -> None:
            """正式结算单查询：按到达顺序聚合多包 bytes，bIsLast 才发一条消息。

            Content 为 GBK 多包；str 形态先按 latin-1 可逆还原。空/超限/
            解码失败在聚合后分类（ErrorID=0 不是错误），不发原文到日志。
            """
            rid = _request_id(nRequestID)
            if _put_query_error(pRspInfo, nRequestID):
                with _SETTLEMENT_LOCK:
                    _SETTLEMENT_PACKETS.pop(rid, None)
                    _SETTLEMENT_TARGET_DAYS.pop(rid, None)
                    _SETTLEMENT_STARTED_AT.pop(rid, None)
                return
            content = getattr(pSettlementInfo, "Content", None) if pSettlementInfo is not None else None
            chunk = _settlement_content_bytes(content)
            with _SETTLEMENT_LOCK:
                packets = _SETTLEMENT_PACKETS.setdefault(rid, [])
                packets.append(chunk)
                if not bIsLast:
                    return
                collected = _SETTLEMENT_PACKETS.pop(rid, [])
                target_day = _SETTLEMENT_TARGET_DAYS.pop(rid, "")
                _SETTLEMENT_STARTED_AT.pop(rid, None)
            if any(item is None for item in collected):
                status, _text = "decode_failed", None
                raw = b""
            else:
                raw = b"".join(item for item in collected if item is not None)
                status, _text = _classify_settlement(raw)
            message: dict[str, Any] = {
                "type": SETTLEMENT_INFO,
                "request_id": rid,
                "status": status,
                "packets": len(collected),
                "trading_day": str(_CMD_STATE.get("trading_day") or ""),
                "requested_trading_day": target_day,
            }
            if status == "ok":
                message["raw_b64"] = base64.b64encode(raw).decode("ascii")
            query_target.put(message)
            # 只记录分类/包数/字节数：原文、客户号、凭证一律不入日志（INV-S3-01）。
            logger.info(
                "[ctp-worker-td] 结算单查询完成 request_id=%s status=%s packets=%s bytes=%s",
                rid,
                status,
                len(collected),
                len(raw),
            )

        def OnFrontDisconnected(self, nReason: int) -> None:
            logger.warning("[ctp-worker-td] 连接断开 reason=%s", nReason)
            with state_lock:
                # F-114：断线后重新计时，避免恢复后一直不 ready 也无人重建。
                # 与 READY/abort 同锁，保证消息顺序确定。
                ready_event.clear()
                q.put({"type": DISCONNECTED, "reason": int(nReason)})

    api = CThostFtdcTraderApi.CreateFtdcTraderApi(_clean_flow(config, "flow_td"))
    spi = _TdSpi()  # 持引用
    api.RegisterSpi(spi)
    api.RegisterFront(config.trade_front)
    api.SubscribePrivateTopic(2)
    api.SubscribePublicTopic(2)
    threading.Thread(target=_watchdog, name="ctp-td-watchdog", daemon=True).start()
    api.Init()
    logger.info("[ctp-worker-td] 已启动")

    deadline = time.time() + lifetime if lifetime else None
    _install_signal_handlers(stop)
    try:
        while True:
            if stop.is_set():
                logger.info("[ctp-worker-td] 收到停止信号，优雅退出")
                break
            if deadline is not None and time.time() >= deadline:
                logger.info("[ctp-worker-td] 存活期到，主动退出")
                break
            # 每轮都清理（不仅空闲时）：高频指令期间半包也要按 TTL 释放。
            _purge_stale_settlement_requests()
            try:
                cmd = cmd_q.get_nowait()
            except Empty:
                time.sleep(0.05)
                continue
            _handle_cmd(
                api,
                cmd,
                order_field,
                action_field,
                acct_field,
                pos_field,
                qry_order_field,
                qry_trade_field,
                qry_settlement_field,
                qry_instrument_field,
            )
    finally:
        stop.set()  # F-114：通知 watchdog 退出（lifetime/信号/认证失败均适用）
        api.Release()
        logger.info("[ctp-worker-td] 已退出")


def run_ctp_worker(
    q: Any,
    cmd_q: Any,
    config: Any,
    contracts: list[str],
    lifetime: float | None = None,
    mode: str = "md",
    query_q: Any = None,
) -> None:
    """子进程入口（模块级函数，spawn 可 pickle）。

    q：子→父实时回报队列；cmd_q：父→子指令队列（td 模式用）；
    query_q：子→父查询响应队列（td 模式独立通道）
    mode："md"=行情，"td"=交易（认证链 + 指令循环）
    """
    # 子进程入口：配置日志（spawn 子进程不继承父进程的 logging 配置）
    # 注意：**不要**在这里 logging.basicConfig——实测会让 CTP 初始化
    # 阶段 SIGSEGV（exitcode=-11，无任何日志）。worker 状态靠队列回报，
    # 日志配置由父进程（spawn import 主模块时）继承。

    # F-115：在 import CTP so / 构造 SWIG field 之前校验配置。超长字段
    # 现在得到带字段名/上限/字节数的 ValidationError，而不是 setter 的裸
    # TypeError；父进程启动前也会校验，不应再走到这里。按实际模式校验：
    # md 不用 AppID/AuthCode，不能被无关字段误杀。
    validate_ctp_config(config, mode="md" if mode == "md" else "td")

    if mode == "td":
        if query_q is None:
            # 查询响应必须走独立队列；缺失时 fail-closed，不回退实时队列。
            raise RuntimeError("td worker 缺少查询响应队列 query_q")
        # 约束 1 的 gc.disable() **不能用于 td**：实测会让子进程在 CTP
        # 初始化前 SIGSEGV（exitcode=-11，无任何日志）——该约束是当初为
        # md worker 的 SWIG 析构崩溃加的，只对 md 生效。
        _run_td(q, cmd_q, config, lifetime, query_q)
        return

    import gc

    gc.disable()  # 约束 1（md 专用：SWIG 对象析构竞态）
    _run_md(q, cmd_q, config, contracts, lifetime)


def _install_signal_handlers(stop: Any) -> None:
    """SIGTERM/SIGINT 优雅停机：置停止标志让主循环走 finally Release()。

    没有这个，compose stop/父进程 terminate 时 daemon 立即死，CTP so
    来不及析构——segfault + 柜台侧连接非优雅关闭（保留 1-2 分钟，
    阻塞下次登录）。7×24 无人值守的基本要求。
    """
    import signal

    def _handler(signum: int, _frame: Any) -> None:
        logger.info("收到信号 %s，优雅停机中", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)


def _run_md(
    q: Any,
    cmd_q: Any,
    config: Any,
    contracts: list[str],
    lifetime: float | None,
) -> None:

    from openctp_ctp.thostmduserapi import (
        CThostFtdcMdApi,
        CThostFtdcMdSpi,
        CThostFtdcReqUserLoginField,
    )

    logged_in = threading.Event()
    # worker 侧维护“当前应订阅集合”。断线只清登录态，不清集合；
    # 重连成功（OnRspUserLogin 再次回调）时按集合全量重订，否则动态追加的
    # 合约会在断线后永久丢失订阅。
    subscriptions: set[str] = {str(code) for code in contracts if code}
    subscriptions_lock = threading.Lock()
    # 约束 2：field 对象预创建（回调线程内构造会 segfault）
    login_field = CThostFtdcReqUserLoginField()
    login_field.BrokerID = config.broker_id
    login_field.UserID = config.user_id
    login_field.Password = config.password

    api: Any = None

    class _Spi(CThostFtdcMdSpi):
        def OnFrontConnected(self) -> None:
            logger.info("[ctp-worker] 前置连接成功 %s", config.md_front)
            api.ReqUserLogin(login_field, 1)

        def OnRspUserLogin(self, pRspUserLogin: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            if pRspInfo is not None and pRspInfo.ErrorID != 0:
                logger.error("[ctp-worker] 登录失败 %s: %s", pRspInfo.ErrorID, pRspInfo.ErrorMsg)
                return
            logged_in.set()
            logger.info("[ctp-worker] 登录成功 TradingDay=%s", getattr(pRspUserLogin, "TradingDay", "?"))
            q.put({"type": READY, "trading_day": str(getattr(pRspUserLogin, "TradingDay", ""))})
            with subscriptions_lock:
                current = sorted(subscriptions)
            if current:
                # 约束 3：bytes list
                encoded = [c.encode("utf-8") for c in current]
                api.SubscribeMarketData(encoded, len(encoded))
                logger.info("[ctp-worker] 已订阅 %s", current)

        def OnRspSubMarketData(self, pSpecific: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            error_id = int(getattr(pRspInfo, "ErrorID", 0) or 0) if pRspInfo is not None else 0
            contract = str(getattr(pSpecific, "InstrumentID", "") or "")
            q.put(
                {
                    "type": SUBSCRIBE_RESULT,
                    "contract": contract,
                    "error_id": error_id,
                    "error_msg": str(getattr(pRspInfo, "ErrorMsg", "") or "") if pRspInfo is not None else "",
                }
            )
            if error_id != 0:
                logger.error(
                    "[ctp-worker] 订阅失败 contract=%s %s: %s",
                    contract,
                    error_id,
                    getattr(pRspInfo, "ErrorMsg", ""),
                )

        def OnRspUnSubMarketData(self, pSpecific: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
            error_id = int(getattr(pRspInfo, "ErrorID", 0) or 0) if pRspInfo is not None else 0
            contract = str(getattr(pSpecific, "InstrumentID", "") or "")
            q.put(
                {
                    "type": UNSUBSCRIBE_RESULT,
                    "contract": contract,
                    "error_id": error_id,
                    "error_msg": str(getattr(pRspInfo, "ErrorMsg", "") or "") if pRspInfo is not None else "",
                }
            )
            if error_id != 0:
                logger.warning(
                    "[ctp-worker] 退订失败 contract=%s %s: %s",
                    contract,
                    error_id,
                    getattr(pRspInfo, "ErrorMsg", ""),
                )

        def OnRtnDepthMarketData(self, pDepthMarketData: Any) -> None:
            # 必须显式提取为纯 Python 值：_field_to_dict 可能带回 SwigPyObject，
            # multiprocessing.Queue 无法 pickle（实踩 TypeError）
            q.put({"type": TICK, "data": _snapshot(pDepthMarketData)})

        def OnFrontDisconnected(self, nReason: int) -> None:
            logger.warning("[ctp-worker] 连接断开 reason=%s", nReason)
            logged_in.clear()
            q.put({"type": DISCONNECTED, "reason": int(nReason)})

    api = CThostFtdcMdApi.CreateFtdcMdApi(_clean_flow(config, "flow_md"))
    spi = _Spi()  # 持引用（否则被 GC 后回调丢失）
    api.RegisterSpi(spi)
    api.RegisterFront(config.md_front)
    api.Init()
    logger.info("[ctp-worker] 已启动（pid 独立进程）contracts=%s", contracts)

    deadline = time.time() + lifetime if lifetime else None
    stop = threading.Event()
    _install_signal_handlers(stop)
    try:
        while True:
            if stop.is_set():
                logger.info("[ctp-worker] 收到停止信号，优雅退出")
                break
            if deadline is not None and time.time() >= deadline:
                logger.info("[ctp-worker] 存活期到，主动退出（内存重置）")
                break
            if cmd_q is None or not logged_in.is_set():
                time.sleep(0.05)
                continue
            # 每轮都清理（不仅空闲时）：高频指令期间半包也要按 TTL 释放。
            _purge_stale_settlement_requests()
            try:
                cmd = cmd_q.get_nowait()
            except Empty:
                time.sleep(0.05)
                continue
            action = cmd.get("action")
            requested = [str(code) for code in (cmd.get("contracts") or []) if code]
            codes = [code.encode("utf-8") for code in requested]
            if not codes:
                continue
            if action == "subscribe":
                # 先记需求再发请求：即使柜台暂时失败，重连后仍会重试；
                # requested 是 worker 内订阅集合的唯一真相源。
                with subscriptions_lock:
                    subscriptions.update(requested)
                api.SubscribeMarketData(codes, len(codes))
                logger.info("[ctp-worker] 动态订阅 %s", requested)
            elif action == "unsubscribe":
                with subscriptions_lock:
                    subscriptions.difference_update(requested)
                api.UnSubscribeMarketData(codes, len(codes))
                logger.info("[ctp-worker] 动态退订 %s", requested)
    finally:
        api.Release()
        logger.info("[ctp-worker] 已退出")
