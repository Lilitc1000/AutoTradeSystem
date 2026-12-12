"""CTP 适配器：三端口真连实现（M2-d）。

设计要点：
- **懒加载**：openctp_ctp 是 C++ 扩展（仅 Linux wheel），模块级不 import；
  Windows 开发机不装它也不影响 mypy/ruff/pytest（适配器 start() 时才加载）。
- **线程模型**：CTP 的 spi 回调在 C++ 线程（同步），而 MessageBus.publish 是
  异步——回调里只做「换算 + 入队」，由 asyncio 消费协程真正发布（线程安全）。
- **已知坑（探针实踩，见 scripts/ctp_probe/）**：
  - SubscribeMarketData 要 list of **bytes**（char*[] typemap）
  - md api 无 Authenticate；td api 必须先 ReqAuthenticate 才能登录
  - 字段对象（CThostFtdcXxxField）而非 dict 作为入参
  - 退出时可能 segfault（openctp atexit 析构，已知技术债）
- **拆分（LF5-B）**：共享类型/常量在 ctp_adapter_types，配置在 ctp_config，
  行情在 ctp_market_data/ctp_market_callbacks，交易查询/回报在
  ctp_trade_queries/ctp_trade_reports；本模块保留交易适配器主干与 SPI 回调注册。
"""

from __future__ import annotations

import asyncio
import multiprocessing
import threading
import time
from collections.abc import Callable
from decimal import Decimal
from queue import Empty
from typing import Any

from ....common.errors import ValidationError
from ....common.instrument import Instrument
from ....common.order_contract import Direction, Offset, PriceType
from ....common.order_dto import OrderCommand
from ....common.types import Money, Price, Quantity
from ...domain.model.order import Order, OrderStatus
from ...domain.ports import AccountPort, OrderPort
from . import mapping
from .ctp_adapter_types import (
    _RESTART_BACKOFF_BASE,
    _RESTART_BACKOFF_MAX,
    _field_to_dict,
    _load_ctp,
    _to_field,
    logger,
)
from .ctp_config import CtpConfig
from .ctp_market_data import CtpMarketData
from .ctp_trade_queries import CtpTradeQueryMixin
from .ctp_trade_reports import CtpTradeReportMixin
from .field_limits import validate_ctp_config
from .worker import AUTH_ERROR, READY, run_ctp_worker


class CtpTradeGateway(CtpTradeQueryMixin, CtpTradeReportMixin, OrderPort):
    """CTP 报单适配器：认证 → 登录 → 报单 → 回报 → 域 Order → 总线。

    看穿式监管流程（官方 td_demo 同款）：
        OnFrontConnected → ReqAuthenticate → OnRspAuthenticate → ReqUserLogin
    """

    def __init__(
        self,
        config: CtpConfig,
        bus: Any,
        instruments: dict[str, Instrument] | None = None,
        record_sink: Callable[[dict[str, Any]], None] | None = None,
        on_session_reset: Callable[[], None] | None = None,
    ) -> None:
        """record_sink：订单生命周期记录（提交/回报/撤单/拒单）回调。

        由 trade_gateway 注入并入队写 PG（订单投影单一写点）；默认 None
        保持适配器可独立单测。

        on_session_reset：worker 重启/断线重连后新会话就绪时回调（父进程
        事件循环内调用）。trade_gateway 用它触发「重启同步 + 重新对账」，
        适配器自身不碰 DB（分层）。
        """
        self.config = config
        self.bus = bus
        self.instruments = instruments or {}
        self._record_sink = record_sink
        self._on_session_reset = on_session_reset
        # 会话代数：READY（首次/重启/重连）与 DISCONNECTED 都会递增。
        # 上层据此立即判定 session.reconciled 过期，禁止沿用旧 true 放行新单。
        self.session_epoch = 0
        self._ready_once = False
        self._orders: dict[str, Order] = {}
        self._order_refs: dict[str, str] = {}
        self._orders_by_ref: dict[str, Order] = {}
        # (FrontID, SessionID, OrderRef) → 域订单（撤单/对账三件套；
        # 重启后从 DB 恢复的旧会话订单只进这里，避免与当前会话同 ref 串单）
        self._orders_by_key: dict[tuple[int, int, str], Order] = {}
        self._order_meta: dict[str, dict[str, Any]] = {}
        # 已发出撤单请求的订单。SimNow 7x24 撤单终态为 OrderStatus=5，
        # 与“未成交过渡”无法仅凭字段区分；仅对撤单请求后的回报把 5 推进
        # CANCELLED，收到终态后清除。
        self._pending_cancel: set[str] = set()
        self._order_ref_seq = int(time.time() * 1000) % 1_000_000_000
        self._protective: dict[str, dict[str, Any]] = {}
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._api: Any = None
        self._ready = threading.Event()
        self._request_id = 0
        self._consumer: asyncio.Task[None] | None = None
        # 账户快照（由 CtpAccount 代理读取）
        self._spi: Any = None
        self._front_id = 0  # 撤单定位三件套（OnRspUserLogin 记录）
        self._session_id = 0
        self._balance: Decimal = Decimal("0")
        self._account: dict[str, Any] = {}
        self._positions: list[Any] = []
        self._account_waiter = threading.Event()
        # ---- CTP worker 子进程（崩溃隔离，见 worker.py）----
        self._mp_queue: Any = None  # 子→父（实时回报）
        # 查询响应独立队列：position/account/order/trade 查询只从
        # 这里取，消费协程只读 _mp_queue，结构上互不抢消息。
        self._query_queue: Any = None  # 子→父（查询响应）
        self._query_lock = threading.Lock()  # 查询串行化，避免响应交叉
        self._query_stale: list[dict[str, Any]] = []  # 超时查询的迟到响应（有上限）
        self._last_position_report: dict[str, Any] | None = None
        self._cmd_queue: Any = None  # 父→子（指令）
        self._worker: Any = None
        self._supervisor: asyncio.Task[None] | None = None
        self._worker_lifetime: float | None = None
        self._restart_count = 0
        # F-114：连续失败计数（worker READY 归零），用于重启退避。
        self._failure_streak = 0
        self._stopping = False

    # ---- OrderPort ----

    def submit(self, command: OrderCommand) -> Order:
        # api 在 worker 子进程内，就绪判据是 worker 存活 + READY。
        # 子进程已死但监督协程尚未发现（≤2s）时也必须拒绝，不能把单塞进
        # 无人消费的 cmd_queue（重启窗口 fail-closed）。
        if self._worker is None or not self._worker.is_alive() or not self._ready.is_set():
            raise RuntimeError("交易会话未就绪，请先 await start()")
        order = Order(
            order_id=f"{command.instance_id}-{command.idempotency_key}",
            idempotency_key=command.idempotency_key,
            instance_id=command.instance_id,
            contract=command.contract,
            symbol=command.symbol,
            direction=command.direction,
            offset=command.offset,
            quantity=command.quantity,
            price_type=command.price_type,
            limit_price=command.limit_price,
            signal_id=command.signal_id,
        )
        self._orders[order.order_id] = order
        self._protective[order.order_id] = {
            "stop_loss_price": command.stop_loss_price,
            "take_profit_price": command.take_profit_price,
            "trailing_mode": command.trailing_mode,
            "trail_distance": command.trail_distance,
        }
        _md, trade = _load_ctp()
        values = mapping.command_to_ctp_input(command)
        # 柜台必填字段（mapping 只做纯映射，连接相关字段由适配器补）
        values["InstrumentID"] = command.contract
        values.setdefault("BrokerID", self.config.broker_id)
        values.setdefault("InvestorID", self.config.user_id)
        values.setdefault("UserID", self.config.user_id)
        instrument = self.instruments.get(command.symbol)
        if instrument is not None:
            # TTS 的关仓路径需要 ExchangeID 才能定位持仓；缺省时可能返回
            # 非标准 1009（标准 CTP 1009 是银期连接失败，不是报单错误）。
            values.setdefault("ExchangeID", instrument.exchange.value)
        order_ref = self._next_order_ref()
        self._order_refs[order.order_id] = order_ref
        self._orders_by_ref[order_ref] = order
        self._orders_by_key[(int(self._front_id), int(self._session_id), order_ref)] = order
        self._order_meta[order.order_id] = {
            "order_ref": order_ref,
            "front_id": int(self._front_id),
            "session_id": int(self._session_id),
        }
        values["OrderRef"] = order_ref
        if command.price_type is PriceType.MARKET:
            values["LimitPrice"] = 0.0
        # 指令经队列下发到 worker 子进程（CTP 调用不在父进程）
        self._send_cmd("submit", values)
        # 挂单阶段即可在 PG 查到订单行（PENDING，filled=0）
        self._emit_order_record(order)
        return order

    def _send_cmd(self, action: str, values: dict[str, Any]) -> None:
        if self._cmd_queue is None:
            raise RuntimeError("交易 worker 未启动，请先 await start()")
        self._cmd_queue.put({"action": action, "values": values})

    def cancel(self, order_id: str) -> Order:
        order = self._orders.get(order_id)
        if order is None:
            raise KeyError(f"订单不存在: {order_id}")
        if self._worker is None or not self._ready.is_set():
            raise RuntimeError("交易会话未就绪")
        # M3：撤单必须用 FrontID+SessionID+OrderRef 三件套，且必须是该订单
        # **提交时**的会话值（重启后新会话无法撤旧会话订单）；禁止 order_id 尾号兜底。
        meta = self._order_meta.get(order_id, {})
        order_ref = str(meta.get("order_ref") or self._order_refs.get(order_id) or "")
        if not order_ref:
            raise RuntimeError(f"订单 {order_id} 缺少 OrderRef，无法撤单（需先从 DB 恢复映射）")
        # 父进程不碰 CTP so（field 构造全在 worker 侧）——纯指令下发，
        # 这也是父进程退出不 segfault 的关键（atexit 析构只存在于子进程）
        values = {
            "BrokerID": self.config.broker_id,
            "InvestorID": self.config.user_id,
            "OrderRef": order_ref,
            "InstrumentID": order.contract,
            "ActionFlag": "0",
            "FrontID": int(meta.get("front_id") or self._front_id),
            "SessionID": int(meta.get("session_id") or self._session_id),
        }
        self._send_cmd("cancel", values)
        # 撤单指令已成功入队才记 pending；回报由事件循环稍后处理，
        # 同步函数内不会与 OnRtnOrder 竞争。
        if not order.is_final:
            self._pending_cancel.add(order_id)
        self._emit_order_record(order)
        return order

    def restore_orders(self, rows: list[dict[str, Any]]) -> None:
        """从 PG 恢复活动订单的内存映射（重启后撤单/回报匹配不依赖进程内状态）。"""
        for row in rows:
            order_id = str(row.get("order_id") or "")
            order_ref = str(row.get("order_ref") or "")
            if not order_id or not order_ref:
                continue
            front_id = int(row.get("front_id") or 0)
            session_id = int(row.get("session_id") or 0)
            order = self._orders.get(order_id)
            if order is None:
                try:
                    order = Order(
                        order_id=order_id,
                        idempotency_key=str(row.get("idempotency_key") or f"restore:{order_id}"),
                        instance_id=str(row.get("instance_id") or "manual"),
                        contract=str(row.get("contract") or ""),
                        symbol=str(
                            row.get("symbol")
                            or "".join(ch for ch in str(row.get("contract") or "") if not ch.isdigit())
                        ),
                        direction=Direction(str(row.get("direction") or "LONG")),
                        offset=Offset(str(row.get("offset") or "OPEN")),
                        quantity=Quantity(Decimal(str(row.get("quantity") or "0"))),
                        price_type=PriceType(str(row.get("price_type") or "LIMIT")),
                        limit_price=(
                            Price(Decimal(str(row["limit_price"])))
                            if row.get("limit_price") not in (None, "")
                            else None
                        ),
                        signal_id=str(row["signal_id"]) if row.get("signal_id") else None,
                        status=OrderStatus(str(row.get("status") or "SUBMITTED")),
                        filled_quantity=Quantity(Decimal(str(row.get("filled_quantity") or "0"))),
                        avg_fill_price=(
                            Decimal(str(row["avg_fill_price"])) if row.get("avg_fill_price") not in (None, "") else None
                        ),
                        reject_reason=str(row["reject_reason"]) if row.get("reject_reason") else None,
                    )
                except (ValueError, ArithmeticError):
                    logger.warning("恢复订单映射失败（数据非法）: %s", order_id)
                    continue
                self._orders[order_id] = order
            self._order_refs[order_id] = order_ref
            self._order_meta[order_id] = {
                "order_ref": order_ref,
                "front_id": front_id,
                "session_id": session_id,
            }
            self._orders_by_key[(front_id, session_id, order_ref)] = order
            if front_id == int(self._front_id) and session_id == int(self._session_id):
                self._orders_by_ref[order_ref] = order
            # 重启后从 PG 恢复保护单参数，成交回报仍能带 stop/take
            # 给 FillWriter 建保护单（不能只依赖 submit 时的进程内内存）。
            self._restore_protective(order_id, row)

    def _restore_protective(self, order_id: str, row: dict[str, Any]) -> None:
        """从 PG 订单行恢复保护单参数；内存已有非空值时不被空值覆盖。"""

        def _price(key: str) -> Decimal | None:
            raw = row.get(key)
            if raw in (None, ""):
                return None
            try:
                return Decimal(str(raw))
            except ArithmeticError:
                return None

        existing = self._protective.get(order_id) or {}
        self._protective[order_id] = {
            "stop_loss_price": _price("stop_loss_price")
            if _price("stop_loss_price") is not None
            else existing.get("stop_loss_price"),
            "take_profit_price": _price("take_profit_price")
            if _price("take_profit_price") is not None
            else existing.get("take_profit_price"),
            "trailing_mode": (
                str(row["trailing_mode"])
                if row.get("trailing_mode") not in (None, "")
                else existing.get("trailing_mode", "NONE")
            ),
            "trail_distance": _price("trail_distance")
            if _price("trail_distance") is not None
            else existing.get("trail_distance"),
        }

    def query(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    # ---- 生命周期 ----

    async def start(self) -> None:
        """启动交易 worker 子进程（崩溃隔离，同 CtpMarketData）。"""
        self._loop = asyncio.get_running_loop()
        if self._worker is None:
            self._start_worker()
            await asyncio.to_thread(self._drain_until_ready, 20)
        self._consumer = asyncio.create_task(self._consume())
        self._supervisor = asyncio.create_task(self._supervise())

    def _start_worker(self) -> None:
        """启动（或重启）交易 worker 子进程。"""
        # F-115：spawn 前校验（同 CtpMarketData）；交易路径用全部认证字段。
        validate_ctp_config(self.config, mode="td")
        ctx = multiprocessing.get_context("spawn")
        if self._mp_queue is None:
            self._mp_queue = ctx.Queue()
        if self._query_queue is None:
            self._query_queue = ctx.Queue()
        if self._cmd_queue is None:
            self._cmd_queue = ctx.Queue()
        self._worker = ctx.Process(
            target=run_ctp_worker,
            args=(self._mp_queue, self._cmd_queue, self.config, [], self._worker_lifetime, "td"),
            kwargs={"query_q": self._query_queue},
            name="ctp-td-worker",
            daemon=True,
        )
        self._worker.start()
        logger.info("CTP 交易 worker 子进程启动 pid=%s", self._worker.pid)

    def _reset_worker_channels(self) -> None:
        """重建父↔子指令/查询队列，丢弃旧会话遗留的 submit 与查询。

        worker 崩溃前已入队但未执行的 submit 若保留，新 worker 会把它当成
        当前会话的指令执行（重复报单）；旧查询响应也可能被新查询取走造成
        串响应。重启时换新队列，旧 submit 随旧队列丢弃；等待旧队列的查询
        会在超时后明确失败（_query 用局部队列引用，不读新队列）。
        """
        ctx = multiprocessing.get_context("spawn")
        self._cmd_queue = ctx.Queue()
        self._query_queue = ctx.Queue()
        self._query_stale.clear()
        logger.warning("CTP 交易 worker 重启：已重建指令/查询队列（旧未执行指令丢弃）")

    def _restart_worker(self) -> None:
        """worker 退出后重启：换会话队列，再拉起子进程。"""
        self._ready.clear()
        self._reset_worker_channels()
        self._start_worker()

    def _drain_until_ready(self, timeout: float) -> None:
        """同步等 worker 的 READY（结算单确认完成）消息。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._ready.is_set():
            try:
                item = self._mp_queue.get(timeout=0.2)
            except Empty:
                continue
            if isinstance(item, dict) and item.get("type") == AUTH_ERROR:
                # F-114：启动等待期内认证失败也要推进 epoch，不能静默吞掉
                self._handle_auth_error(item)
                continue
            if isinstance(item, dict) and item.get("type") == READY:
                self._front_id = int(item.get("front_id", 0))
                self._session_id = int(item.get("session_id", 0))
                self._ready.set()
                self._ready_once = True
                self._failure_streak = 0
                self.session_epoch += 1
                logger.info("CTP 交易 worker 登录就绪（td，FrontID=%s SessionID=%s）", self._front_id, self._session_id)
                return

    def _restart_delay(self) -> float:
        """连续失败后的重启退避（秒）：首次立即，之后 2/4/8/… 上限 60。"""
        if self._failure_streak <= 1:
            return 0.0
        # 指数封顶：长时间窗口外积累的失败次数不能让 2**n 溢出。
        exponent = min(self._failure_streak - 2, 8)
        return min(
            _RESTART_BACKOFF_MAX,
            _RESTART_BACKOFF_BASE * (2.0**exponent),
        )

    def _handle_auth_error(self, item: dict[str, Any]) -> None:
        """认证/登录失败或就绪超时：立即失效会话并推进 epoch。

        F-114：旧实现 worker 只 return，父进程会话状态不变（epoch 冻结），
        上层 30s resync 持续报「交易会话未就绪」。现在失败同样推进 epoch，
        worker 主动退出后由 ``_supervise`` 重建；窗口恢复即可重新认证。
        """
        self._ready.clear()
        self.session_epoch += 1
        logger.error(
            "CTP 交易认证链错误 source=%s error_id=%s: %s（epoch=%s，等待 worker 重建）",
            item.get("source"),
            item.get("error_id"),
            item.get("error_msg") or "-",
            self.session_epoch,
        )

    async def _supervise(self) -> None:
        """worker 崩溃/退出/认证失败 → 重建。

        7×24 无人值守：重启本身不等于恢复——新 worker READY 时递增
        ``session_epoch`` 并触发 ``on_session_reset``，由上层（trade_gateway）
        执行「先 fail-closed、再查柜台三类快照、应用修复、重新对账」，
        避免适配器直接依赖 DB。

        F-114：连续失败（窗口外 4097/认证失败）按 0/2/4/…/60s 退避，
        避免窗口外重启风暴；任一 READY 把失败计数归零。
        """
        while True:
            await asyncio.sleep(2)
            if self._stopping or self._worker is None:
                continue
            if not self._worker.is_alive():
                self._restart_count += 1
                self._failure_streak += 1
                delay = self._restart_delay()
                logger.warning(
                    "CTP 交易 worker 退出（exitcode=%s），第 %d 次重启，%s（epoch=%s）",
                    self._worker.exitcode,
                    self._restart_count,
                    f"{delay:.0f}s 后重建" if delay else "立即重建",
                    self.session_epoch,
                )
                self._ready.clear()
                if delay:
                    await asyncio.sleep(delay)
                    if self._stopping:
                        continue
                try:
                    self._restart_worker()
                except ValidationError as exc:
                    # F-115：配置非法不是临时故障，停止重建（等人工修正账号）。
                    logger.error("CTP 交易配置非法，停止 worker 重建：%s", exc)
                    self._stopping = True
                    return

    async def stop(self) -> None:
        self._stopping = True
        if self._consumer is not None:
            self._queue.put_nowait(None)
            try:
                await asyncio.wait_for(self._consumer, timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                self._consumer.cancel()
            self._consumer = None
        if self._supervisor is not None:
            self._supervisor.cancel()
            self._supervisor = None
        if self._worker is not None and self._worker.is_alive():
            logger.info("终止 CTP 交易 worker pid=%s", self._worker.pid)
            self._worker.terminate()
            self._worker.join(timeout=5)
        self._worker = None

    def _make_spi(self, spi_base: type[Any]) -> Any:
        owner = self

        class _TdSpi(spi_base):
            def OnFrontConnected(self) -> None:
                _md, trade = _load_ctp()
                field = _to_field(
                    {
                        "BrokerID": owner.config.broker_id,
                        "UserID": owner.config.user_id,
                        "AppID": owner.config.app_id,
                        "AuthCode": owner.config.auth_code,
                    },
                    trade.CThostFtdcReqAuthenticateField,
                )
                owner._api.ReqAuthenticate(field, 1)

            def OnRspAuthenticate(
                self, _pRspAuthenticateField: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool
            ) -> None:
                if pRspInfo is not None and pRspInfo.ErrorID != 0:
                    return
                _md, trade = _load_ctp()
                field = _to_field(
                    {
                        "BrokerID": owner.config.broker_id,
                        "UserID": owner.config.user_id,
                        "Password": owner.config.password,
                    },
                    trade.CThostFtdcReqUserLoginField,
                )
                owner._api.ReqUserLogin(field, 2)

            def OnRspUserLogin(self, pRspUserLogin: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
                if pRspInfo is not None and pRspInfo.ErrorID != 0:
                    return
                owner._front_id = int(pRspUserLogin.FrontID)
                owner._session_id = int(pRspUserLogin.SessionID)
                # CTP 规范：交易日首次报单前必须确认结算单（快期/vnpy 自动做；
                # 夜盘联调实证：确认链路是报单前置步骤）
                confirm = _to_field(
                    {"BrokerID": owner.config.broker_id, "InvestorID": owner.config.user_id},
                    _load_ctp()[1].CThostFtdcSettlementInfoConfirmField,
                )
                owner._api.ReqSettlementInfoConfirm(confirm, 3)

            def OnRspSettlementInfoConfirm(
                self, _pSettlementInfoConfirm: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool
            ) -> None:
                if pRspInfo is not None and pRspInfo.ErrorID != 0:
                    return
                # 结算单确认完成后才解锁 ready（submit 前置条件）
                owner._ready.set()

            def OnRtnOrder(self, pOrder: Any) -> None:
                owner._on_order(_field_to_dict(pOrder))

            def OnRtnTrade(self, pTrade: Any) -> None:
                fill = mapping.ctp_trade_to_fill(_field_to_dict(pTrade))
                order = owner._match_order(str(fill.get("order_ref", "")))
                if order is None:
                    return
                # 迟到成交/订单已终态时也要继续发布，不能因状态机异常丢成交。
                owner._apply_trade_fill(order, fill)
                owner._emit_order_record(order)
                if owner._loop is not None:
                    owner._loop.call_soon_threadsafe(
                        owner._queue.put_nowait,
                        {
                            "order_id": order.order_id,
                            "instance_id": order.instance_id,
                            "symbol": order.symbol,
                            # R-23.4：平仓成交即使 order_id 未登记在策略运行时，
                            # 也要能从 payload 判断开平并释放归属；显式补全后
                            # 再让 fill 覆盖（值一致，对既有消费方无影响）。
                            "contract": str(fill.get("contract") or order.contract),
                            "direction": str(fill.get("direction") or order.direction),
                            "offset": str(fill.get("offset") or order.offset),
                            "quantity": str(fill.get("quantity", order.quantity)),
                            "trade_id": str(fill.get("trade_id") or ""),
                            "status": str(order.status),
                            "filled_quantity": str(order.filled_quantity),
                            "avg_fill_price": str(order.avg_fill_price),
                            **fill,
                            # 账号隔离：FillWriter 要求成交必须带 account_id，
                            # 缺失即 fail-closed 拒绝落库；这里以会话账号为准。
                            "account_id": owner.config.account_id,
                        },
                    )

            def OnRspQryOrder(self, pOrder: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
                """对账：柜台订单回填本地（仅重建仍存在的订单）。"""
                if pOrder is None:
                    return
                payload = _field_to_dict(pOrder)
                order = owner._match_order(str(payload.get("OrderRef", "")))
                if order is None:
                    return
                status = mapping.ctp_to_order_status(
                    str(payload.get("OrderStatus", "")),
                    str(payload.get("OrderSubmitStatus", "0")),
                    pending_cancel=order.order_id in owner._pending_cancel,
                )
                # 状态迁移必须走聚合根的合法路径（非法迁移说明本地状态已过期，跳过）
                owner._apply_status(order, status, payload)

            def OnRspQryTradingAccount(
                self, pTradingAccount: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool
            ) -> None:
                if pTradingAccount is None:
                    return
                payload = _field_to_dict(pTradingAccount)
                # Balance 才是客户权益；缺失时不得用 Available 冒充。
                balance = payload.get("Balance")
                if balance not in (None, ""):
                    owner._balance = Decimal(str(balance))
                if bIsLast:
                    owner._account_waiter.set()

            def OnRspQryInvestorPosition(
                self, pInvestorPosition: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool
            ) -> None:
                if pInvestorPosition is None:
                    return
                payload = _field_to_dict(pInvestorPosition)
                if str(payload.get("Position", "0")) != "0":
                    owner._positions.append(payload)
                if bIsLast:
                    owner._account_waiter.set()

            def OnRspError(self, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
                return

        return _TdSpi()

    def _next_order_ref(self) -> str:
        """生成 12 位递增数字 OrderRef。

        SimNow/TTS 对 OrderRef 的要求：同一会话内唯一且递增；用 order_id
        哈希尾号在 SimNow 会因前导字母被 atoll 解析为 0，触发 22（重复报单）。
        """
        self._order_ref_seq += 1
        return str(self._order_ref_seq % 1_000_000_000)

    def _match_order(self, order_ref: str, front_id: int | None = None, session_id: int | None = None) -> Order | None:
        """按三件套匹配（有 FrontID/SessionID 时）；成交回报无会话字段时按当前会话 ref。"""
        if not order_ref:
            return None
        if front_id and session_id:
            order = self._orders_by_key.get((int(front_id), int(session_id), order_ref))
            if order is not None:
                return order
        order = self._orders_by_ref.get(order_ref)
        if order is not None:
            return order
        # 成交回报不带 FrontID/SessionID；重启后从 DB 恢复的旧订单若 ref
        # 唯一可安全匹配（仍有歧义则不猜，交对账/修复通道处理）。
        candidates = [
            candidate for order_id, candidate in self._orders.items() if self._order_refs.get(order_id) == order_ref
        ]
        return candidates[0] if len(candidates) == 1 else None


class CtpAccount(AccountPort):
    """CTP 账户视图：复用 CtpTradeGateway 的会话（一个 api 一个会话）。

    用法：
        gateway = CtpTradeGateway(config, bus)
        await gateway.start()
        account = CtpAccount(gateway)
        account.balance()      # 同步查询客户权益 Balance（内部等回调）
    """

    def __init__(self, gateway: CtpTradeGateway) -> None:
        self._gateway = gateway

    def balance(self) -> Money:
        return self._gateway.balance_snapshot()

    def positions(self) -> list[Any]:
        return self._gateway.position_snapshot()


__all__ = ["CtpConfig", "CtpMarketData", "CtpTradeGateway", "CtpAccount"]
