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
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import multiprocessing
import threading
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime
from decimal import Decimal
from queue import Empty
from typing import Any

from ....common.account_ports import ActiveAccountCredentialPort
from ....common.errors import ValidationError
from ....common.instrument_registry import get_instrument
from ....common.market_data_dto import Bar, Tick
from ....common.order_dto import OrderCommand
from ....common.ports import AccountPort, MarketDataPort, OrderPort
from ....common.settings import settings
from ....common.types import Money, Price, Quantity
from ...domain.model.instrument import Instrument
from ...domain.model.order import Offset, Order, OrderStatus, PriceType
from ...domain.model.signal import Direction
from ..market_data.bar_aggregator import BarAggregator
from . import mapping
from .ctp_session_profile import ctp_session_profile_or_default
from .field_limits import validate_ctp_config
from .worker import (
    ACCOUNT,
    ACCOUNT_DONE,
    ACTION_ERROR,
    AUTH_ERROR,
    DISCONNECTED,
    ORDER,
    ORDER_ERROR,
    ORDER_SNAPSHOT,
    ORDER_SNAPSHOT_DONE,
    POSITION,
    POSITION_DONE,
    QUERY_ERROR,
    READY,
    SETTLEMENT_INFO,
    SUBSCRIBE_RESULT,
    TICK,
    TRADE,
    TRADE_SNAPSHOT,
    TRADE_SNAPSHOT_DONE,
    UNSUBSCRIBE_RESULT,
    run_ctp_worker,
)

logger = logging.getLogger(__name__)

# F-114：worker 连续异常退出（窗口外 4097/认证失败）时的重启退避。
# 首次失败立即重建（尽快自愈），之后 2/4/8/… 直至上限 60s，避免重启风暴；
# 任一 READY 都会把失败计数归零。上限必须在 CTP 柜台连接保留时间（1-2 分钟）
# 之内，保证窗口恢复后一个周期内即可重新认证/登录。
_RESTART_BACKOFF_BASE = 2.0
_RESTART_BACKOFF_MAX = 60.0

# B3：撤单请求的“正常失败”——柜台报单已全成交/已撤销/已终结，不能再撤。
# 这类结果只记录日志与投影，不得写入 reject_reason（reject_reason 仅表示
# 拒单原因，SUBMITTED 状态残留“撤单错误”会污染 W1-06 语义）。
_BENIGN_CANCEL_ERROR_IDS = frozenset({26})
_BENIGN_CANCEL_KEYWORDS = ("已全成交", "已撤销", "不能再撤", "不可撤", "已终结")

# P2-04/B9：柜台 OnRtnOrder 拒单时 StatusMsg 可能为空。拒单必须留下可读、
# 可区分的占位原因（后续 OnRspOrderInsert/OnErrRtnOrderInsert 带真实
# ErrorID/ErrorMsg 到达时替换），否则 orders.reject_reason 为 NULL，
# 审计与 API 展示无法解释拒单。纯映射函数在 mapping.py，供 broker_sync 复用。


def _is_benign_cancel_error(error_id: Any, error_msg: Any) -> bool:
    """CTP 撤单错误是否为“已终结/不可撤”的正常结果。"""
    try:
        if int(error_id) in _BENIGN_CANCEL_ERROR_IDS:
            return True
    except (TypeError, ValueError):
        pass
    text = str(error_msg or "")
    return any(keyword in text for keyword in _BENIGN_CANCEL_KEYWORDS)


def _load_ctp() -> tuple[Any, Any]:
    """懒加载 CTP API（返回 (md_api, trade_api) 模块）。"""
    try:
        from openctp_ctp import thostmduserapi as md_api
        from openctp_ctp import thosttraderapi as td_api
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise RuntimeError(
            "openctp_ctp 未安装或不可加载（Linux C++ 扩展）。"
            "M2-b 联调前执行: pip install openctp-ctp 并确认容器 locale 正常"
        ) from exc
    return md_api, td_api


def _to_field(values: dict[str, Any], field_cls: type[Any]) -> Any:
    """dict → CTP 字段对象（SWIG 入参要求结构体，非 dict）。"""
    field = field_cls()
    for key, value in values.items():
        if value is None:
            continue
        setattr(field, key, value)
    return field


# 结算单查询持 `_query_lock` 的最长时限。该锁同时串行资金/持仓/委托查询；
# 30s 会让连续超时拖住对账/资金页，S3-B 收紧为 10s（work 内查询 15s 上限，
# 网关有独立 30s task 超时兜底）。
SETTLEMENT_QUERY_TIMEOUT_SECONDS = 10.0


def _ctp_trading_day(value: str | date | datetime | None) -> str:
    """TradingDay → ``YYYYMMDD``（空=柜台最近一份）；非法值抛 ValidationError。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    text = str(value).strip()
    if not text:
        return ""
    digits = text.replace("-", "").replace("/", "")
    if len(digits) == 8 and digits.isdigit():
        try:
            return datetime.strptime(digits, "%Y%m%d").strftime("%Y%m%d")
        except ValueError as exc:
            raise ValidationError(f"TradingDay 不是合法日期：{text!r}") from exc
    try:
        return datetime.fromisoformat(text).strftime("%Y%m%d")
    except ValueError as exc:
        raise ValidationError(f"TradingDay 必须为 YYYYMMDD：{text!r}") from exc


class CtpConfig:
    """CTP 连接配置（默认从 settings 读，SimNow 凭证走 .env）。"""

    def __init__(
        self,
        broker_id: str = "9999",
        user_id: str = "",
        password: str = "",
        app_id: str = "simnow_client_test",
        auth_code: str = "0000000000000000",
        md_front: str = "tcp://182.254.243.31:40011",
        trade_front: str = "tcp://182.254.243.31:40001",
        flow_dir: str = "/tmp/futures_ctp",
        account_id: int | None = None,
        ctp_session_profile: str = "STANDARD",
    ) -> None:
        """flow_dir：CTP 流文件目录（必须本地可写；容器 /workspace 是 9p 挂载，
        CTP 在其上创建 CFlow 文件会失败，故默认放 /tmp）。

        account_id：F80-A 起行情写端必须带账号上下文，用于生成
        ``md:ctp:last:{account_id}:{contract}``。来自 .env 的全局配置没有
        账号归属（None），行情适配器据此拒绝写快照（fail-closed），
        不得用 0/None 冒充账号。

        ctp_session_profile：F80-D 账号级 CTP 服务窗口（STANDARD /
        SIMNOW_7X24），由 active account 行读取，行情与交易共用；未知值
        回落 STANDARD。
        """
        self.broker_id = broker_id
        self.user_id = user_id
        self.password = password
        self.app_id = app_id
        self.auth_code = auth_code
        self.md_front = md_front
        self.trade_front = trade_front
        self.flow_dir = flow_dir
        self.account_id = account_id
        self.ctp_session_profile = ctp_session_profile_or_default(
            ctp_session_profile
        ).value
        # F-115：构造期不做统一校验——同一份配置可能只用于 md（行情登录
        # 不写 AppID/AuthCode），统一校验会让 md_gateway 因无关字段误杀。
        # 由 _start_worker / run_ctp_worker 按实际路径（mode）校验。

    def validate(self, mode: str = "td") -> None:
        """按使用路径校验字段长度；超长抛 ``ValidationError``（F-115）。"""
        validate_ctp_config(self, mode=mode)

    def flow_path(self, name: str) -> str:
        """确保 flow 子目录存在并返回（CTP CreateFtdcXxxApi 入参）。"""
        import os  # noqa: PLC0415 - 仅此处需要

        path = os.path.join(self.flow_dir, name)
        os.makedirs(path, exist_ok=True)
        return path

    @classmethod
    def from_settings(cls) -> CtpConfig:
        return cls(
            broker_id=settings.ctp_broker_id,
            user_id=settings.simnow_user_id,
            password=settings.simnow_password,
            app_id=settings.simnow_app_id,
            auth_code=settings.simnow_auth_code,
            md_front=settings.ctp_md_front,
            trade_front=settings.ctp_trade_front,
        )

    @classmethod
    async def from_active_account(
        cls,
        owner_id: int | None = None,
        *,
        credentials: ActiveAccountCredentialPort | None = None,
    ) -> CtpConfig | None:
        """激活交易账号（经 kernel 凭证端口）→ CtpConfig（含 account_id）。

        F80-A：行情写端必须按账号隔离 Redis key，因此不再回落 .env
        （全局配置没有账号归属，无法生成合法 CTP 快照键）。无端口、无 active
        账号、DB/解密失败或 account_id 非法时一律返回 None（fail-closed）。
        owner_id 传入时只取该用户的激活账号（M4-F-3）。

        G-08-C/E20：本适配层不再 import ``AccountService``；凭证端口由组合根
        注入（实现负责解密）。本方法日志只记录 account_id 与失败类型，绝不
        打印密码/AuthCode 或异常原文。
        """
        if credentials is None:
            logger.error("未注入激活账号凭证端口，行情配置不可用（fail-closed）")
            return None
        try:
            items = list(await credentials.active_credentials())
        except Exception as exc:  # noqa: BLE001 - DB/解密失败必须 fail-closed
            logger.error("读取激活交易账号失败（%s），行情配置不可用", type(exc).__name__)
            return None
        if owner_id is not None:
            items = [item for item in items if item.owner_id == owner_id]
        if not items:
            logger.error("无激活交易账号，行情配置不可用（fail-closed）")
            return None
        item = items[0]
        raw_account_id = item.account_id
        if isinstance(raw_account_id, bool) or raw_account_id is None:
            logger.error("激活交易账号缺少合法 account_id，行情配置不可用（fail-closed）")
            return None
        try:
            account_id = int(raw_account_id)
        except (TypeError, ValueError):
            logger.error("激活交易账号 account_id 非法，行情配置不可用（fail-closed）")
            return None
        if account_id <= 0:
            logger.error("激活交易账号 account_id 非法，行情配置不可用（fail-closed）")
            return None
        if len(items) > 1:
            logger.warning(
                "存在 %d 个激活交易账号，本批行情会话仍为单账号，使用 account_id=%s",
                len(items),
                account_id,
            )
        return cls(
            broker_id=item.broker_id or "",
            user_id=item.user_id or "",
            password=item.password or "",
            app_id=item.app_id or "",
            auth_code=item.auth_code or "",
            md_front=item.md_front or "",
            trade_front=item.trade_front or "",
            account_id=account_id,
            ctp_session_profile=item.ctp_session_profile or "STANDARD",
        )


class CtpMarketData(MarketDataPort):
    """CTP 行情适配器：worker 回报 → tick/quote 快照（**不发布 canonical md.bar**）。

    S3（2026-11-16 review）：``md.bar.{symbol}`` 的唯一来源是 ``tq_stream``
    （1m final + 本地聚合）。CTP 是账号级行情，只写 tick 总线与
    ``md:ctp:last:{account_id}:{contract}`` 快照；CTP-A（2026-11-22）起可由
    ``set_tick_observer`` 注入的每账号 bar 管道发布**源频道**
    ``md.bar.ctp.{symbol}``，但 canonical ``md.bar.{symbol}`` 仍只由 tq_stream
    写，避免下游无法区分定稿来源。本类的 ``BarAggregator`` 只服务
    ``latest_bar`` 端口读法，绝不 publish_bar。

    用法（异步）：
        md = CtpMarketData(config, bus, instruments)
        md.subscribe(["rb2601"])
        await md.start()      # 连接、登录、订阅、起消费协程
        ...
        await md.stop()       # Release
    """

    def __init__(
        self,
        config: CtpConfig,
        bus: Any,
        instruments: dict[str, Instrument] | None = None,
        interval_minutes: int = 1,
    ) -> None:
        self.config = config
        self.bus = bus
        self.instruments = instruments or {}
        self.interval_minutes = interval_minutes
        self._aggregators: dict[str, BarAggregator] = {}
        self._contract_to_symbol: dict[str, str] = {}
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tick_count = 0
        self._api: Any = None
        self._spi: Any = None
        self._ctp_thread: threading.Thread | None = None
        self._subscribed: list[str] = []
        self._ready = threading.Event()
        self._consumer: asyncio.Task[None] | None = None
        # F80-A：无 account_id 上下文时只告警一次，避免每 tick 刷屏。
        self._missing_account_warned = False
        # F80-C1：动态订阅/退订与能力探测（md_gateway 注入）。
        # tick_listener(contract, epoch) 在每笔合约匹配 tick 时回调；subscription_listener
        # (contract, action, ok, error_id, error_msg) 在柜台订阅/退订结果回来时回调。
        self._tick_listener: Callable[[str, int], Any] | None = None
        self._subscription_listener: Callable[[str, str, bool, int, str], Any] | None = None
        # session_listener(state: "up"|"down")：worker 登录就绪/柜台断线回调。
        # md_gateway 用它把 capability 置 session_down，避免读到 TTL 内的旧快照
        # 继续当作可执行行情。
        self._session_listener: Callable[[str], Any] | None = None
        # CTP-A：bar 聚合用的 tick 观察者（组件隔离，不用能力探测的
        # tick_listener——后者只带 contract/epoch，不含行情字段）。
        self._tick_observer: Callable[[str, Tick], Any] | None = None
        # ---- CTP worker 子进程（崩溃隔离，见 worker.py）----
        self._mp_queue: Any = None  # multiprocessing.Queue（子→父）
        self._cmd_queue: Any = None  # multiprocessing.Queue（父→子，动态订阅/退订）
        self._worker: Any = None  # multiprocessing.Process
        self._supervisor: asyncio.Task[None] | None = None
        self._worker_lifetime: float | None = None
        self._restart_count = 0
        self._stopping = False
        # F80 会话代次：每次 down（断线/暂停/崩溃/停止）递增。TICK 必须
        # 同时满足 ready 且 epoch 与 manager 当前代次一致，防止 down 后
        # 父进程队列残留 TICK 把 capability 写回 verified。
        self._session_epoch = 0
        self._dropped_stale_ticks = 0

    # ---- MarketDataPort ----

    @property
    def snapshot_account_id(self) -> int | None:
        """行情快照使用的账号；None/非法 = 不可写 CTP 快照（fail-closed）。"""
        account_id = self.config.account_id
        if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id <= 0:
            return None
        return account_id

    @property
    def session_epoch(self) -> int:
        """当前会话代次；down 即递增，父进程用它拒绝旧会话 tick。"""
        return self._session_epoch

    @property
    def subscribed_contracts(self) -> tuple[str, ...]:
        """当前会话应订阅的合约（含窗口外动态追加）；用于断线会话标记。"""
        return tuple(self._subscribed)

    @property
    def ready(self) -> bool:
        """worker 已登录且进程存活；未就绪时动态订阅/退订指令会丢失。

        md_gateway 的协调器与 worker 启动并发：worker 未就绪前下发控制指令
        会被 ``_send_cmd`` 丢弃（worker/队列尚未建立），但 manager 已把状态
        标成 pending_unsub，之后不会再重发。协调器必须先等本属性为 True
        再对齐订阅计划。
        """
        return self._ready.is_set() and self._worker is not None and self._worker.is_alive()

    def subscribe(self, symbols: Sequence[str]) -> None:
        missing = [s for s in symbols if s not in self.instruments]
        if missing:
            raise ValueError(f"品种未注册: {missing}")
        self._subscribed = list(symbols)
        # 合约 → 品种映射（CTP 订阅用合约代码，聚合/总线用品种）
        self._contract_to_symbol = {c: inst.symbol for c, inst in self.instruments.items()}
        for s in symbols:
            self._aggregators.setdefault(s, BarAggregator(s, self.interval_minutes))
        # 已连接则立即订阅（未连接时由 start() 在登录后补订）
        if self._api is not None and self._ready.is_set():
            self._request_subscribe()

    def set_listeners(
        self,
        *,
        tick: Callable[[str, int], Any] | None = None,
        subscription: Callable[[str, str, bool, int, str], Any] | None = None,
        session: Callable[[str], Any] | None = None,
    ) -> None:
        """注入 F80-C1 能力探测回调（均可为 async 函数）。

        ``session`` 在 worker READY 时收到 ``"up"``、柜台 DISCONNECTED 时收到
        ``"down"``；行情会话断线必须让读端立即 fail-closed。
        """
        self._tick_listener = tick
        self._subscription_listener = subscription
        self._session_listener = session

    def set_tick_observer(self, observer: Callable[[str, Tick], Any] | None) -> None:
        """注入 bar 聚合用的 tick 观察者（CTP-A，md_gateway 每账号 bar 管道）。

        与 ``set_listeners(tick=...)`` 的能力探测回调相互独立：观察者拿到完整
        ``Tick``/合约，用于 1m 聚合与源频道发布；回调异常只告警，不得中断
        快照/总线发布（bar 是派生数据，行情主链路不能因聚合失败停摆）。
        """
        self._tick_observer = observer

    def subscribe_contracts(self, contracts: Sequence[str]) -> list[str]:
        """按合约动态订阅（F80-C1）；返回本次真正新增的合约。

        未注册品种自动从 ``instrument_registry`` 补齐；无法识别的合约跳过并
        告警（不以伪合约发起订阅）。worker 未启动时只记录，启动时随初始
        ``_subscribed`` 一起下发；已启动则走父→子指令队列。
        """
        added: list[str] = []
        for contract in contracts:
            code = str(contract or "").strip()
            if not code or code in self._subscribed:
                continue
            instrument = self.instruments.get(code)
            if instrument is None:
                symbol = "".join(ch for ch in code if not ch.isdigit())
                try:
                    instrument = get_instrument(symbol)
                except (KeyError, ValueError):
                    logger.warning("CTP 动态订阅跳过未注册合约: %s", code)
                    continue
                self.instruments[code] = instrument
            self._subscribed.append(code)
            self._contract_to_symbol[code] = instrument.symbol
            self._aggregators.setdefault(
                instrument.symbol, BarAggregator(instrument.symbol, self.interval_minutes)
            )
            added.append(code)
        if added:
            self._send_cmd({"action": "subscribe", "contracts": added})
        return added

    def unsubscribe_contracts(self, contracts: Sequence[str]) -> list[str]:
        """按合约动态退订（引用归零且宽限到期后由 manager 调用）。"""
        removed: list[str] = []
        for contract in contracts:
            code = str(contract or "").strip()
            if not code or code not in self._subscribed:
                continue
            self._subscribed.remove(code)
            self._contract_to_symbol.pop(code, None)
            removed.append(code)
        if removed:
            self._send_cmd({"action": "unsubscribe", "contracts": removed})
        return removed

    def _send_cmd(self, command: dict[str, Any]) -> None:
        """动态订阅/退订指令 → worker；worker 未启动时由初始列表覆盖。"""
        if self._cmd_queue is not None and self._worker is not None:
            self._cmd_queue.put(command)

    def latest_bar(self, symbol: str, interval_minutes: int) -> Bar | None:
        agg = self._aggregators.get(symbol)
        if agg is None or agg.interval_minutes != interval_minutes:
            return None
        return agg.flush()

    # ---- 生命周期 ----

    @classmethod
    def create(
        cls,
        config: CtpConfig,
        bus: Any,
        instruments: dict[str, Instrument] | None = None,
        interval_minutes: int = 1,
        worker_lifetime: float | None = None,
    ) -> CtpMarketData:
        """同步工厂：启动 CTP worker **子进程** 并等登录就绪。

        为什么改成子进程（M2 工程化）：openctp 的 SWIG 崩溃发生在 C++ 扩展侧，
        同进程会带走整个 worker（聚合状态/Redis 连接/心跳全丢，夜盘实测崩率
        ~50%）。隔离后崩溃只杀子进程，父进程重启即可，业务状态无感（vnpy 架构）。

        worker_lifetime：子进程存活秒数（None=常驻）；到期主动退出由父进程重启，
        兼作禁 GC 进程的内存重置机制。

        注意：本方法只构造对象——worker 在 run()/start() 里启动（那时
        subscribe() 已完成，合约列表才不为空；spawn 子进程是全新解释器，
        不存在"asyncio 帧创建 api"的 SWIG 约束）。
        """
        self = cls(config, bus, instruments, interval_minutes)
        self._worker_lifetime = worker_lifetime
        return self

    async def start(self) -> None:
        """一步启动（测试/Fake 场景）：起 worker + 等就绪 + 起消费/监督协程。"""
        await self.resume()

    async def resume(self) -> bool:
        """启动/恢复行情会话；返回是否真的（重新）拉起了 worker。

        F80-D：账号行情窗口恢复后由 md_gateway 调用。worker 子进程按
        ``_subscribed``（含窗口外动态追加的合约）重新订阅，父进程聚合/消费
        协程与 bus 保持不变。幂等：worker/监督协程已存在时不重复创建。
        """
        self._loop = asyncio.get_running_loop()
        started = False
        if self._worker is None:
            self._start_worker()
            ready = await asyncio.to_thread(self._drain_until_ready, 20)
            self._restart_count = 0
            started = True
            logger.info(
                "CTP 行情 worker 已（重新）启动，按当前 %d 个合约重订", len(self._subscribed)
            )
            if ready:
                # 重连 READY = 新会话可用，但首 tick 前仍是 pending/unknown；
                # reader 会拦旧快照，直到 on_tick 置 verified。
                await self._notify_session("up")
        if self._consumer is None:
            self._consumer = asyncio.create_task(self._consume())
        # 监督协程（崩溃重启）在 start/run/resume 路径都要有——否则暂停恢复后
        # worker 崩了无人重启
        if self._supervisor is None:
            self._supervisor = asyncio.create_task(self._supervise())
        return started

    async def pause(self) -> bool:
        """窗口外主动停止 worker；返回是否真的停止了进程。

        F80-D：不设置 ``_stopping``（与 ``stop()`` 区分），窗口恢复可
        ``resume()``。停止前先取消监督协程，避免它把主动终止误判为崩溃重启；
        保留 consumer 协程/队列/聚合器/订阅集合，恢复后状态连续。
        """
        if self._worker is None and self._supervisor is None:
            return False
        supervisor = self._supervisor
        self._supervisor = None
        if supervisor is not None:
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor
        self._ready.clear()
        # 窗口外暂停等同会话不可用：先让读端失效，旧快照不得继续可执行。
        await self._notify_session("down")
        worker = self._worker
        self._worker = None
        if worker is not None and worker.is_alive():
            logger.info("CTP 行情 worker 暂停（行情窗口外）pid=%s", worker.pid)
            worker.terminate()
            await asyncio.to_thread(worker.join, 5)
        return worker is not None


    def _start_worker(self) -> None:
        """启动（或重启）CTP worker 子进程。"""
        # F-115：duck-typed/反序列化后的配置也必须在 spawn 前校验，
        # 否则子进程会在 SWIG field 赋值时抛裸 TypeError。md 路径只校验
        # 行情登录实际使用的字段（app_id/auth_code 不参与）。
        validate_ctp_config(self.config, mode="md")
        ctx = multiprocessing.get_context("spawn")
        if self._mp_queue is None:
            self._mp_queue = ctx.Queue()
        if self._cmd_queue is None:
            self._cmd_queue = ctx.Queue()
        self._worker = ctx.Process(
            target=run_ctp_worker,
            args=(
                self._mp_queue,
                self._cmd_queue,
                self.config,
                list(self._subscribed),
                self._worker_lifetime,
                "md",
            ),
            name="ctp-md-worker",
            daemon=True,
        )
        self._worker.start()
        logger.info("CTP worker 子进程启动 pid=%s contracts=%s", self._worker.pid, self._subscribed)

    def _drain_until_ready(self, timeout: float) -> bool:
        """同步消费队列直到 worker 登录就绪；返回是否真的就绪（超时为 False）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._ready.is_set():
            try:
                item = self._mp_queue.get(timeout=0.2)
            except Empty:
                continue
            if isinstance(item, dict) and item.get("type") == READY:
                self._ready.set()
                logger.info("CTP 行情 worker 登录就绪（md）")
                break
        return self._ready.is_set()

    async def run(self, max_runtime_seconds: int = 0) -> None:
        """asyncio 侧：消费 worker 队列 + 监督子进程 + 常驻。

        max_runtime_seconds>0：到时父进程主动退出（守护重启，重置内存）。
        """
        self._loop = asyncio.get_running_loop()
        # worker 在 subscribe 之后启动（合约列表此时已就绪）
        await self.resume()
        started = asyncio.get_running_loop().time()
        while True:
            await asyncio.sleep(1)
            if max_runtime_seconds > 0 and asyncio.get_running_loop().time() - started >= max_runtime_seconds:
                logger.info("到达 max_runtime=%ds，主动退出（守护将重启）", max_runtime_seconds)
                return

    async def _restart_if_dead(self) -> bool:
        """worker 退出检测：先标记会话 down，再按需重建（返回是否发生重启）。"""
        if self._stopping or self._worker is None:
            return False
        if self._worker.is_alive():
            return False
        self._restart_count += 1
        logger.warning(
            "CTP worker 退出（exitcode=%s），第 %d 次重启",
            self._worker.exitcode,
            self._restart_count,
        )
        self._ready.clear()
        # 崩溃/退出期间旧快照仍在 TTL 内：必须先置 session_down，读端立即
        # fail-closed；新 worker READY 只回到 pending，首 tick 才 verified。
        await self._notify_session("down")
        try:
            self._start_worker()
        except ValidationError as exc:
            # F-115：配置非法不是临时故障，停止重建（等人工修正账号）。
            logger.error("CTP 行情配置非法，停止 worker 重建：%s", exc)
            self._stopping = True
        return True

    async def _supervise(self) -> None:
        """子进程监督：worker 崩溃/退出则重启（崩溃隔离的核心逻辑）。"""
        while True:
            await asyncio.sleep(2)
            await self._restart_if_dead()

    async def stop(self) -> None:
        self._stopping = True
        # 主动退出同样让读端立即失效：旧快照不得在 120s 执行时效内被复用。
        await self._notify_session("down")
        if self._consumer is not None:
            # 不 flush/发布 bar：md.bar 唯一源是 tq_stream（S3 不混源）。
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
            logger.info("终止 CTP worker 子进程 pid=%s", self._worker.pid)
            self._worker.terminate()
            self._worker.join(timeout=5)
        self._worker = None

    # ---- 内部 ----

    def _request_subscribe(self) -> None:
        if not self._subscribed or self._api is None:
            return
        codes = [s.encode("utf-8") for s in self._subscribed]
        self._api.SubscribeMarketData(codes, len(codes))


    async def _consume(self) -> None:
        """父进程侧消费：worker 子进程消息 → tick 映射 → 快照/总线。

        用协程轮询（get_nowait + sleep）而非阻塞线程取：tick 量小（rb 每秒
        2-4 笔），轮询开销可忽略，且彻底避开阻塞线程挂住事件循环的坑。
        """
        assert self._mp_queue is not None
        while True:
            try:
                item = self._mp_queue.get_nowait()
            except Empty:
                # 同时处理父进程内部队列（stop 的 sentinel 走这里）
                try:
                    inner = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    await asyncio.sleep(0.05)
                    continue
                if inner is None:
                    return
                continue
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == READY:
                self._ready.set()
                logger.info("CTP 行情 worker 登录就绪（md，父进程消费）")
                await self._notify_session("up")
            elif kind == DISCONNECTED:
                logger.warning("CTP 连接断开（worker 上报 reason=%s）", item.get("reason"))
                await self._notify_session("down")
            elif kind == TICK:
                if not self._ready.is_set():
                    # down 后队列里的残留 TICK：不得写快照/聚合/能力。
                    self._dropped_stale_ticks += 1
                    if self._dropped_stale_ticks % 50 == 1:
                        logger.warning(
                            "丢弃会话未就绪的残留 TICK（累计 %d 笔，epoch=%s）",
                            self._dropped_stale_ticks,
                            self._session_epoch,
                        )
                    continue
                await self._on_tick(item.get("data") or {}, epoch=self._session_epoch)
            elif kind in (SUBSCRIBE_RESULT, UNSUBSCRIBE_RESULT):
                await self._on_subscription_result(kind, item)

    async def _on_subscription_result(self, kind: str, item: dict[str, Any]) -> None:
        """柜台订阅/退订结果 → 能力探测回调（denied 与 no_tick 分开）。"""
        contract = str(item.get("contract") or "")
        if not contract:
            return
        error_id = int(item.get("error_id") or 0)
        error_msg = str(item.get("error_msg") or "")
        # 订阅/退订都以柜台 ErrorID 判定成败：error_id=0（含 "CTP:No Error"）即成功。
        # 旧实现要求 kind == SUBSCRIBE_RESULT，把成功的退订回执（error_id=0）判成失败，
        # 触发 mark_unsubscribe_failed → 每轮重试并写回 subscribed+unknown（C5 现场）。
        ok = error_id == 0
        action = "subscribe" if kind == SUBSCRIBE_RESULT else "unsubscribe"
        if ok:
            # F-80-C 可观测性：成功回执也留痕，便于核对订阅/退订实际生效。
            logger.info("CTP %s 成功 contract=%s error_id=0", action, contract)
        elif kind == SUBSCRIBE_RESULT:
            logger.error("CTP 订阅被拒 contract=%s error_id=%s: %s", contract, error_id, error_msg or "-")
        else:
            logger.warning(
                "CTP 退订失败 contract=%s error_id=%s: %s", contract, error_id, error_msg or "-"
            )
        callback = self._subscription_listener
        if callback is None:
            return
        result = callback(contract, action, ok, error_id, error_msg)
        if inspect.isawaitable(result):
            await result

    async def _notify_session(self, state: str) -> None:
        """会话状态回调（up/down）；down 递增 epoch 并清 ready（F80 会话代次）。"""
        if state == "down":
            self._session_epoch += 1
            self._ready.clear()
        callback = self._session_listener
        if callback is None:
            return
        try:
            result = callback(state)
            if inspect.isawaitable(result):
                await result
        except Exception:  # noqa: BLE001 - 状态回调失败只告警，不能停止行情消费
            logger.exception("CTP 行情会话状态回调失败 state=%s", state)

    async def _notify_tick(self, contract: str, epoch: int) -> None:
        callback = self._tick_listener
        if callback is None:
            return
        result = callback(contract, epoch)
        if inspect.isawaitable(result):
            await result

    async def _on_tick(self, payload: dict[str, Any], *, epoch: int | None = None) -> None:
        """tick → 映射 → 聚合 → 发布（原在 spi 回调线程内，现移到父进程）。"""
        contract = str(payload.get("InstrumentID", ""))
        if not contract:
            return
        symbol = self._contract_to_symbol.get(contract, contract)
        tick = mapping.ctp_depth_to_tick(payload, symbol=symbol)
        self._tick_count += 1
        if self._tick_count % 20 == 1:
            logger.debug(
                "CTP tick 流: %s 第 %d 笔 last=%s", contract, self._tick_count, payload.get("LastPrice")
            )
        # 只维护 latest_bar 的端口读法，不发布 canonical md.bar（S3：canonical 唯一源 TQ）
        agg = self._aggregators.get(symbol)
        if agg is None:
            agg = BarAggregator(symbol, self.interval_minutes)
            self._aggregators[symbol] = agg
        agg.on_tick(tick)
        # P1：原始 tick 上总线（五档/OHLC/昨收）+ Redis 快照（行情 API/REST 读取）
        tick_payload = mapping.tick_to_payload(tick)
        tick_payload["contract"] = contract
        tick_payload["source"] = "ctp"
        tick_payload["depth_levels"] = min(len(tick.bids), len(tick.asks))
        # F80-A：CTP 快照按账号 + 合约隔离写 md:ctp:last，禁止写 TQ 的 md:last。
        # 无 account_id（.env 全局配置/测试替身）时 fail-closed：不写任何快照键。
        account_id = self.snapshot_account_id
        if account_id is None:
            if not self._missing_account_warned:
                logger.error(
                    "CTP 行情缺少合法 account_id，拒绝写快照（fail-closed，不写 md:last/md:ctp:last）"
                )
                self._missing_account_warned = True
        else:
            tick_payload["account_id"] = account_id
            await self.bus.save_ctp_quote_snapshot(account_id, contract, tick_payload)
        await self.bus.publish_tick(tick_payload)
        # CTP-A：bar 源频道聚合（md.bar.ctp.*）；失败只告警，不影响行情主链路。
        observer = self._tick_observer
        if observer is not None:
            try:
                result = observer(contract, tick)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - bar 聚合失败不能中断 tick/快照发布
                logger.exception("CTP tick 观察者回调失败 contract=%s", contract)
        # F80-C1：合约匹配 tick 是唯一的能力验证依据（不假设有行情权限）。
        # 只对当前实际订阅的合约上报，避免柜台推送的漂移合约伪造 verified。
        if contract in self._subscribed:
            await self._notify_tick(
                contract, self._session_epoch if epoch is None else epoch
            )


class CtpTradeGateway(OrderPort):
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
        # B7：已发出撤单请求的订单。SimNow 7x24 撤单终态为 OrderStatus=5，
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
        self._deferred: list[dict[str, Any]] = []  # 兼容旧路径：缓存的回报
        # 兼容旧 worker：查询响应若误入实时队列，先缓存不丢（正式路径走
        # _query_queue；见 _handle_report 的告警）。
        self._snapshot_orders: list[dict[str, Any]] = []
        self._snapshot_trades: list[dict[str, Any]] = []
        self._snapshot_order_done = threading.Event()
        self._snapshot_trade_done = threading.Event()
        # ---- CTP worker 子进程（崩溃隔离，见 worker.py）----
        self._mp_queue: Any = None  # 子→父（实时回报）
        # 查询响应独立队列（W1-07）：position/account/order/trade 查询只从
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
        # 无人消费的 cmd_queue（W1-08 重启窗口 fail-closed）。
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
        # B7：撤单指令已成功入队才记 pending；回报由事件循环稍后处理，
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
                            Decimal(str(row["avg_fill_price"]))
                            if row.get("avg_fill_price") not in (None, "")
                            else None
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
            # P0-2：重启后从 PG 恢复保护单参数，成交回报仍能带 stop/take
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
        """P1-3：重建父↔子指令/查询队列，丢弃旧会话遗留的 submit 与查询。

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

    # ---- 账户/持仓/对账查询（AccountPort 由 CtpAccount 代理到此）----
    #
    # W1-07：查询响应走独立 _query_queue，与 _consume 读取的 _mp_queue
    # 完全分离。查询必须收到对应的 *_DONE；超时/柜台错误直接抛异常
    # （禁止把“没查到”当“柜台无数据”）。为空但收到 DONE 才是合法空快照。

    @property
    def ready(self) -> bool:
        """当前 CTP 会话是否可用于报单/查询（worker 存活且已登录）。"""
        return (
            self._worker is not None
            and self._worker.is_alive()
            and self._ready.is_set()
        )

    def _next_request_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _query(
        self,
        action: str,
        item_type: str,
        done_type: str,
        *,
        timeout: float = 10.0,
        values: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """同步查询柜台并收集响应（独立查询队列 + request_id 关联）。"""
        if not self.ready:
            raise RuntimeError("交易会话未就绪")
        if self._query_queue is None:
            raise RuntimeError("交易 worker 缺少查询响应队列")
        # P1-3：绑定本次查询的队列对象。worker 重启会换新队列，本查询继续
        # 等旧队列 → 明确超时失败，绝不会读到新会话的响应造成串响应。
        queue = self._query_queue
        request_id = self._next_request_id()
        with self._query_lock:
            self._send_cmd(action, {**(values or {}), "request_id": request_id})
            collected: list[dict[str, Any]] = []
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    item = queue.get(timeout=0.2)
                except Empty:
                    continue
                if not isinstance(item, dict):
                    continue
                item_request = int(item.get("request_id") or 0)
                if item_request and item_request != request_id:
                    # 迟到的旧查询响应：记录 + 有上限缓存，不静默吞掉 POSITION。
                    if len(self._query_stale) >= 100:
                        self._query_stale.pop(0)
                    self._query_stale.append(item)
                    logger.warning(
                        "收到过期柜台查询响应 type=%s request_id=%s（当前 %s）",
                        item.get("type"),
                        item_request,
                        request_id,
                    )
                    continue
                kind = item.get("type")
                if kind == QUERY_ERROR:
                    raise RuntimeError(
                        "柜台查询失败 "
                        f"{action} ErrorID={item.get('error_id')} {item.get('error_msg')}"
                    )
                if kind == item_type:
                    collected.append(item.get("data") or {})
                elif kind == done_type:
                    return collected
            raise TimeoutError(f"柜台查询超时 {action}（{timeout:.0f}s 未收到 {done_type}）")

    def account_snapshot(self) -> dict[str, Any]:
        """查询完整资金快照（Available/Balance/CurrMargin/PositionProfit/CloseProfit）。"""
        rows = self._query("query_account", ACCOUNT, ACCOUNT_DONE)
        if not rows:
            raise RuntimeError("柜台资金查询返回空快照")
        data = rows[-1]
        self._account = dict(data)
        # Balance = 客户权益；Available = 可用资金。P2-08：缺失 Balance 时
        # 只保留上次已知 Balance，绝不回落 Available 冒充权益。
        balance = data.get("Balance")
        if balance not in (None, ""):
            self._balance = Decimal(str(balance))
        return dict(self._account)

    def balance_snapshot(self) -> Money:
        """查询客户权益 Balance（同步，10 秒超时）。

        W2-05：旧实现返回 Available（可用资金），展示的 equity 偏小；
        可用资金请用 ``available_snapshot`` 或 ``account_snapshot()["Available"]``。
        P2-08：Balance 缺失时抛错（fail-closed），不得静默回落 Available
        或 0；调用方不得写结算权益。
        """
        account = self.account_snapshot()
        raw = account.get("Balance")
        if raw in (None, ""):
            raise RuntimeError("柜台资金快照缺少 Balance（客户权益），拒绝用 Available 代替")
        return Money(Decimal(str(raw)))

    def available_snapshot(self) -> Money:
        """查询可用资金 Available（同步，10 秒超时）。"""
        account = self.account_snapshot()
        return Money(Decimal(str(account.get("Available", "0") or "0")))

    def position_snapshot(self) -> list[Any]:
        """查询持仓（独立查询通道，同步，10 秒超时）。"""
        rows = self._query("query_position", POSITION, POSITION_DONE)
        self._positions = list(rows)
        return list(rows)

    def _reconciliation_snapshot_sync(self) -> dict[str, Any]:
        """同步查询柜台委托/成交/持仓 + 资金 TradingDay（供对账与重启同步复用）。

        W2-11：查询逐项记录发起/完成与数量，日志可证明不是只查持仓；
        任一查询超时/ErrorID!=0 直接抛错，由调用方保持 fail-closed。

        资金查询只为取 ``TradingDay``（柜台当前交易日）：成交快照的
        ``TradeDate`` 是单笔成交所属日，不能代表当前交易日（SimNow 7x24
        快照可能保留上一交易日成交），对账口径必须用 TradingDay。
        """
        account = self.config.user_id
        # 每轮对账（每账号 30s）都会发起四类查询；发起/完成明细只用于排障，
        # 放 DEBUG 避免刷屏。失败仍由 _query 抛错并由上层记 ERROR/WARNING。
        logger.debug("柜台查询发起：ReqQryOrder（account=%s）", account)
        orders = self._query(
            "query_order",
            ORDER_SNAPSHOT,
            ORDER_SNAPSHOT_DONE,
            values={"BrokerID": self.config.broker_id, "InvestorID": self.config.user_id},
        )
        logger.debug("柜台查询完成：ReqQryOrder 返回 %d 笔（account=%s）", len(orders), account)
        logger.debug("柜台查询发起：ReqQryTrade（account=%s）", account)
        trades = self._query(
            "query_trade",
            TRADE_SNAPSHOT,
            TRADE_SNAPSHOT_DONE,
            values={"BrokerID": self.config.broker_id, "InvestorID": self.config.user_id},
        )
        logger.debug("柜台查询完成：ReqQryTrade 返回 %d 笔（account=%s）", len(trades), account)
        logger.debug("柜台查询发起：ReqQryInvestorPosition（account=%s）", account)
        positions = self._query("query_position", POSITION, POSITION_DONE)
        logger.debug(
            "柜台查询完成：ReqQryInvestorPosition 返回 %d 行（account=%s）",
            len(positions),
            account,
        )
        logger.debug("柜台查询发起：ReqQryTradingAccount（account=%s）", account)
        account_rows = self._query("query_account", ACCOUNT, ACCOUNT_DONE)
        trading_day = ""
        for row in account_rows:
            trading_day = str(row.get("TradingDay") or "").strip()
            if trading_day:
                break
        logger.debug(
            "柜台查询完成：ReqQryTradingAccount 返回 %d 行，TradingDay=%s（account=%s）",
            len(account_rows),
            trading_day or "<空>",
            account,
        )
        return {
            "positions": positions,
            "orders": orders,
            "trades": trades,
            "trading_day": trading_day,
        }

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        """查询柜台持仓/委托/成交快照 + 当前交易日（对账用，独立查询队列）。"""
        if not self.ready:
            raise RuntimeError("交易会话未就绪")
        return await asyncio.to_thread(self._reconciliation_snapshot_sync)

    async def sync_state(self) -> dict[str, Any]:
        """主动拉取柜台四类快照（重启/重连修复通道的查询步骤）。

        本方法只查询，不写本地账本——应用修复由 application 层
        ``apply_broker_snapshot`` 完成（W2-11 复用同一入口）。
        """
        return await self.reconciliation_snapshot()

    def _query_settlement_sync(
        self, trading_day: str | date | datetime | None, *, timeout: float
    ) -> dict[str, Any]:
        """同步查询正式结算单（S3-A 只读通道，独立查询队列 + request_id）。

        与 ``_query`` 同构，但 SETTLEMENT_INFO 是一条终态消息（worker 在
        bIsLast 时一次性发出），因此收到即返回；status 交由上层分类
        （ok/empty/too_large/decode_failed），柜台 ErrorID!=0 仍抛异常。
        """
        if not self.ready:
            raise RuntimeError("交易会话未就绪")
        if self._query_queue is None:
            raise RuntimeError("交易 worker 缺少查询响应队列")
        queue = self._query_queue
        request_id = self._next_request_id()
        values: dict[str, Any] = {
            "BrokerID": self.config.broker_id,
            "InvestorID": self.config.user_id,
            # S3-B：job 的 DATE/ISO 在入口规范为 YYYYMMDD；char[9] 不接受 ISO。
            "TradingDay": _ctp_trading_day(trading_day),
        }
        with self._query_lock:
            self._send_cmd(
                "query_settlement", {**values, "request_id": request_id}
            )
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    item = queue.get(timeout=0.2)
                except Empty:
                    continue
                if not isinstance(item, dict):
                    continue
                item_request = int(item.get("request_id") or 0)
                if item_request and item_request != request_id:
                    if len(self._query_stale) >= 100:
                        self._query_stale.pop(0)
                    self._query_stale.append(item)
                    logger.warning(
                        "收到过期结算单查询响应 request_id=%s（当前 %s）",
                        item_request,
                        request_id,
                    )
                    continue
                kind = item.get("type")
                if kind == QUERY_ERROR:
                    raise RuntimeError(
                        "柜台结算单查询失败 "
                        f"ErrorID={item.get('error_id')} {item.get('error_msg')}"
                    )
                if kind == SETTLEMENT_INFO:
                    return item
            raise TimeoutError(
                f"柜台结算单查询超时（{timeout:.0f}s 未收到 {SETTLEMENT_INFO}）"
            )

    async def query_settlement(
        self,
        trading_day: str | date | datetime | None = None,
        *,
        timeout: float = SETTLEMENT_QUERY_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """查询正式结算单（异步；worker 查询在独立线程，不阻塞事件循环）。

        返回 worker 的 SETTLEMENT_INFO 消息（status/packets/trading_day/
        raw_b64）；网关只做只读中转，不落库、不改订单路径。
        """
        return await asyncio.to_thread(
            self._query_settlement_sync, trading_day, timeout=timeout
        )

    # ---- 内部 ----

    def _make_spi(self, spi_base: type[Any]) -> Any:
        owner = self

        class _TdSpi(spi_base):  # type: ignore[misc, valid-type]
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
                            # 再让 fill 覆盖（值一致，兼容既有消费方）。
                            "contract": str(fill.get("contract") or order.contract),
                            "direction": str(fill.get("direction") or order.direction),
                            "offset": str(fill.get("offset") or order.offset),
                            "quantity": str(fill.get("quantity", order.quantity)),
                            "trade_id": str(fill.get("trade_id") or ""),
                            "status": str(order.status),
                            "filled_quantity": str(order.filled_quantity),
                            "avg_fill_price": str(order.avg_fill_price),
                            **fill,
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
                # P2-08：Balance 才是客户权益；缺失时不得用 Available 冒充。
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

    def _match_order(
        self, order_ref: str, front_id: int | None = None, session_id: int | None = None
    ) -> Order | None:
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
            candidate
            for order_id, candidate in self._orders.items()
            if self._order_refs.get(order_id) == order_ref
        ]
        return candidates[0] if len(candidates) == 1 else None

    def _emit_order_record(
        self,
        order: Order,
        payload: dict[str, Any] | None = None,
        *,
        reject_reason: str | None = None,
    ) -> None:
        """向订单投影写点发送当前订单快照（不抛异常，避免影响交易主链）。"""
        if self._record_sink is None:
            return
        payload = payload or {}
        meta = self._order_meta.get(order.order_id, {})
        try:
            front_id = int(payload.get("FrontID") or meta.get("front_id") or self._front_id or 0)
            session_id = int(
                payload.get("SessionID") or meta.get("session_id") or self._session_id or 0
            )
            order_ref = str(
                payload.get("OrderRef")
                or meta.get("order_ref")
                or self._order_refs.get(order.order_id)
                or ""
            )
            protective = self._protective.get(order.order_id, {})
            # P2-05：柜台报单时间/交易日原样透传（不做日期拼接/时区转换）；
            # 成交/提交投影没有这两个字段时保持 None，由 upsert 只补齐不覆盖。
            broker_insert_time = str(
                payload.get("InsertTime") or payload.get("OrderInsertTime") or ""
            ).strip() or None
            broker_trading_day = str(payload.get("TradingDay") or "").strip() or None
            self._record_sink(
                {
                    "order_id": order.order_id,
                    "order_ref": order_ref or None,
                    "front_id": front_id or None,
                    "session_id": session_id or None,
                    "instance_id": order.instance_id,
                    "signal_id": order.signal_id,
                    "contract": order.contract,
                    "symbol": order.symbol,
                    "direction": str(order.direction),
                    "offset": str(order.offset),
                    "quantity": str(order.quantity),
                    "price_type": str(order.price_type),
                    "limit_price": (
                        str(order.limit_price) if order.limit_price is not None else None
                    ),
                    "status": str(order.status),
                    "filled_quantity": str(order.filled_quantity),
                    "avg_fill_price": (
                        str(order.avg_fill_price) if order.avg_fill_price is not None else None
                    ),
                    "reject_reason": reject_reason or order.reject_reason,
                    "stop_loss_price": (
                        str(protective.get("stop_loss_price"))
                        if protective.get("stop_loss_price") is not None
                        else None
                    ),
                    "take_profit_price": (
                        str(protective.get("take_profit_price"))
                        if protective.get("take_profit_price") is not None
                        else None
                    ),
                    "trailing_mode": protective.get("trailing_mode") or "NONE",
                    "trail_distance": (
                        str(protective.get("trail_distance"))
                        if protective.get("trail_distance") is not None
                        else None
                    ),
                    "broker_insert_time": broker_insert_time,
                    "broker_trading_day": broker_trading_day,
                }
            )
        except Exception:  # noqa: BLE001 - 投影失败不能中断交易回报处理
            logger.exception("订单投影回报失败: %s", order.order_id)

    def _apply_status(
        self,
        order: Order,
        status: OrderStatus,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """按状态机合法路径推进；非法迁移（本地已过期）忽略。

        P2-04/B9：快照拒单同样优先用 StatusMsg，缺失时落状态码占位原因。
        """
        try:
            if status is OrderStatus.SUBMITTED and order.status is OrderStatus.PENDING:
                order.submit()
            elif status is OrderStatus.CANCELLED and not order.is_final:
                order.cancel()
            elif status is OrderStatus.REJECTED and not order.is_final:
                order.reject(mapping.reject_reason_from_ctp(payload or {}))
        except Exception:  # noqa: BLE001 - 非法迁移不致命（状态机已记录原因）
            return
        finally:
            if order.is_final:
                self._pending_cancel.discard(order.order_id)

    async def _consume(self) -> None:
        """父进程侧：处理 worker 回报（委托/成交/资金）+ 发布 fill。

        用协程轮询（同 CtpMarketData），避免阻塞线程挂住事件循环。
        """
        assert self._mp_queue is not None
        while True:
            # 先处理 balance 同步轮询时缓存的回报（不丢消息）
            while self._deferred:
                await self._handle_report(self._deferred.pop(0))
            try:
                item = self._mp_queue.get_nowait()
            except Empty:
                try:
                    inner = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    await asyncio.sleep(0.05)
                    continue
                if inner is None:
                    return
                await self.bus.publish("trade.fill", inner)
                continue
            if isinstance(item, dict):
                try:
                    await self._handle_report(item)
                except Exception:  # noqa: BLE001  # 单条回报异常不杀死消费协程
                    logger.exception("回报处理异常: %s", item.get("type"))

    async def _handle_report(self, item: dict[str, Any]) -> None:
        """分发 worker 上报消息。"""
        kind = item.get("type")
        if kind == ORDER:
            self._on_order(item.get("data") or {})
        elif kind == ORDER_ERROR:
            self._on_order_error(
                item.get("data") or {},
                item.get("error_id"),
                item.get("error_msg"),
                item.get("source"),
            )
        elif kind == ACTION_ERROR:
            self._on_action_error(
                item.get("data") or {},
                item.get("error_id"),
                item.get("error_msg"),
                item.get("source"),
            )
        elif kind == TRADE:
            await self._on_trade(item.get("data") or {})
        elif kind == ACCOUNT:
            self._on_account(item.get("data") or {})
        elif kind == POSITION:
            # 查询响应本应走独立 _query_queue；若实时路径收到（旧 worker/
            # 异常），缓存并告警而不是静默丢弃。
            self._last_position_report = dict(item.get("data") or {})
            logger.warning("实时回报通道收到 POSITION，已缓存（查询应走独立队列）")
        elif kind == ORDER_SNAPSHOT:
            self._snapshot_orders.append(item.get("data") or {})
            logger.warning("实时回报通道收到 ORDER_SNAPSHOT，已缓存（查询应走独立队列）")
        elif kind == ORDER_SNAPSHOT_DONE:
            self._snapshot_order_done.set()
        elif kind == TRADE_SNAPSHOT:
            self._snapshot_trades.append(item.get("data") or {})
            logger.warning("实时回报通道收到 TRADE_SNAPSHOT，已缓存（查询应走独立队列）")
        elif kind == TRADE_SNAPSHOT_DONE:
            self._snapshot_trade_done.set()
        elif kind == READY:
            # worker 崩溃重启后会话号会变化；撤单三件套必须用新会话的
            # FrontID/SessionID（旧订单从 DB 恢复的会话值仍保留在 meta）。
            self._front_id = int(item.get("front_id") or self._front_id or 0)
            self._session_id = int(item.get("session_id") or self._session_id or 0)
            self._ready.set()
            self._ready_once = True
            self._failure_streak = 0
            self.session_epoch += 1
            logger.info(
                "CTP 交易 worker 登录就绪（td，父进程消费，FrontID=%s SessionID=%s epoch=%s）",
                self._front_id,
                self._session_id,
                self.session_epoch,
            )
            if self._on_session_reset is not None:
                # 首次 start 的 READY 由 _drain_until_ready 消费，不会走到这里；
                # 此处所有 READY 都是重启/重连/首次超时后迟到，均需上层重新同步。
                try:
                    self._on_session_reset()
                except Exception:  # noqa: BLE001 - 回调失败不能杀死消费协程
                    logger.exception("会话重建回调失败")
        elif kind == AUTH_ERROR:
            # F-114：认证/登录失败/就绪超时先 fail-closed，worker 随后退出，
            # 由 _supervise 重建；期间上层按 epoch 变化重新同步。
            self._handle_auth_error(item)
        elif kind == DISCONNECTED:
            # 断线即刻失效：清 ready + 递增 epoch，上层在重连 READY 前
            # 不能沿用旧 reconciled=true 放行新单。
            self._ready.clear()
            self.session_epoch += 1
            logger.warning(
                "CTP 交易连接断开 reason=%s（epoch=%s，等待重连）",
                item.get("reason"),
                self.session_epoch,
            )

    def _on_order_error(
        self,
        payload: dict[str, Any],
        error_id: Any = None,
        error_msg: Any = None,
        source: str | None = None,
    ) -> None:
        """报单错误回调（OnRspOrderInsert/OnErrRtnOrderInsert/OnRspError）→ 拒单投影。

        这些回调不经过 OnRtnOrder：若丢弃，柜台同步拒单在本地永远显示
        PENDING/SUBMITTED（W1-06 盲区）。source 只进日志，不改变拒单原因/状态机。
        """
        order = self._match_order(
            str(payload.get("OrderRef", "")),
            int(payload.get("FrontID") or 0) or None,
            int(payload.get("SessionID") or 0) or None,
        )
        reason = mapping.ctp_error_reason("CTP 报单错误", error_id, error_msg)
        if order is None:
            logger.warning(
                "收到无法匹配的报单错误回报（source=%s）：%s data=%s", source, reason, payload
            )
            return
        if not order.is_final:
            try:
                order.reject(reason)
            except Exception:  # noqa: BLE001 - 状态机已过期仍需落原因
                order.reject_reason = reason
            self._emit_order_record(order, reject_reason=reason)
        elif order.status is OrderStatus.REJECTED and mapping.is_placeholder_reject_reason(
            order.reject_reason
        ):
            # P2-04/B9：OnRtnOrder 先到且 StatusMsg 为空时只落了占位原因；
            # 随后到达的真实 ErrorID/ErrorMsg 必须替换占位，不能因终态丢弃。
            order.reject_reason = reason
            self._emit_order_record(order, reject_reason=reason)
            logger.warning(
                "订单 %s 已拒单，补齐真实拒单原因（source=%s）：%s",
                order.order_id,
                source,
                reason,
            )
        else:
            logger.warning("订单 %s 已终态仍收到报单错误（source=%s）：%s", order.order_id, source, reason)
            self._emit_order_record(order)
        logger.warning("订单 %s 报单被拒（source=%s）：%s", order.order_id, source, reason)

    def _on_action_error(
        self,
        payload: dict[str, Any],
        error_id: Any = None,
        error_msg: Any = None,
        source: str | None = None,
    ) -> None:
        """撤单错误回调（OnRspOrderAction/OnErrRtnOrderAction）→ 告警 + 投影。

        撤单失败不改变订单原状态，但必须留下 reject_reason 并刷新投影，
        避免“撤单没成功”在本地不可见。

        B3：ErrorID=26（及“已全成交/已撤销/不可撤”等等价结果）不是拒单，
        只记录日志并刷新投影，绝不写 reject_reason；真正拒单错误才写。
        source 只进日志（区分 OnRspOrderAction/OnErrRtnOrderAction），不改变状态机。
        """
        order = self._match_order(
            str(payload.get("OrderRef", "")),
            int(payload.get("FrontID") or 0) or None,
            int(payload.get("SessionID") or 0) or None,
        )
        reason = mapping.ctp_error_reason("CTP 撤单错误", error_id, error_msg)
        if order is None:
            logger.warning(
                "收到无法匹配的撤单错误回报（source=%s）：%s data=%s", source, reason, payload
            )
            return
        if _is_benign_cancel_error(error_id, error_msg):
            logger.info(
                "订单 %s 撤单结果为已终结/不可撤（source=%s ErrorID=%s %s），"
                "状态保持 %s，不写 reject_reason",
                order.order_id,
                source,
                error_id,
                error_msg,
                order.status.value,
            )
            self._emit_order_record(order)
            return
        if not order.is_final:
            order.reject_reason = reason
            self._pending_cancel.discard(order.order_id)
            self._emit_order_record(order, reject_reason=reason)
        logger.warning("订单 %s 撤单失败（source=%s）：%s", order.order_id, source, reason)

    def _on_order(self, payload: dict[str, Any]) -> None:
        """委托回报 → 域订单状态机 + 订单投影（原在 spi 回调线程内，现移到父进程）。"""
        order_ref = str(payload.get("OrderRef", ""))
        order = self._match_order(
            order_ref,
            int(payload.get("FrontID") or 0) or None,
            int(payload.get("SessionID") or 0) or None,
        )
        if order is None:
            return
        raw_status = str(payload.get("OrderStatus", ""))
        # B1：CTP OrderStatus=3（未成交不在队列）/5（未知）是过渡回报，
        # mapping 已将其映射为 SUBMITTED，不能再无条件 return——否则
        # 柜台 3/3（已接受）时本地永远停在 PENDING，周期对账报状态不一致。
        # 3/5 绝不能置 CANCELLED；真正撤单只认 OrderStatus=4。
        status = mapping.ctp_to_order_status(
            raw_status,
            str(payload.get("OrderSubmitStatus", "0")),
            pending_cancel=order.order_id in self._pending_cancel,
        )
        if status is OrderStatus.SUBMITTED and order.status is OrderStatus.PENDING:
            order.submit()
        elif status is OrderStatus.CANCELLED and not order.is_final:
            order.cancel()
        elif status is OrderStatus.REJECTED:
            # P2-04/B9：StatusMsg 为空也要落可读占位原因；若先前的空/占位
            # 原因收到带 StatusMsg 的回报，则升级为真实原因。
            reason = mapping.reject_reason_from_ctp(payload)
            if not order.is_final:
                order.reject(reason)
            elif order.status is OrderStatus.REJECTED and mapping.is_placeholder_reject_reason(
                order.reject_reason
            ):
                order.reject_reason = reason
        if order.is_final:
            self._pending_cancel.discard(order.order_id)
        self._emit_order_record(order, payload)

    def _apply_trade_fill(self, order: Order, fill: dict[str, Any]) -> None:
        """把成交应用到订单状态机；失败只告警，绝不阻断成交发布/落库。

        竞态：撤单回报可能先于成交回报到达（order 已 CANCELLED），旧实现
        ``partial_fill`` 抛异常后整条 fill 丢失。成交落库与状态机解耦后，
        FillWriter 仍能按 trade_id 幂等落库并修正订单累计量（P1-6）。
        """
        try:
            qty = Decimal(str(fill.get("quantity", "0")))
            price = Decimal(str(fill.get("price", "0")))
            if qty > 0:
                order.partial_fill(Quantity(qty), price)
        except Exception as exc:  # noqa: BLE001 - 状态机异常不能吞掉成交
            logger.warning(
                "成交应用订单状态机失败（成交仍需落库）order_id=%s trade_id=%s: %s",
                order.order_id,
                fill.get("trade_id"),
                exc,
            )

    async def _on_trade(self, payload: dict[str, Any]) -> None:
        """成交回报 → 域订单部分成交（本笔量）+ 订单投影 + fill 发布。"""
        fill = mapping.ctp_trade_to_fill(payload)
        order = self._match_order(str(fill.get("order_ref", "")))
        if order is None:
            return
        self._apply_trade_fill(order, fill)
        self._emit_order_record(order)
        await self.bus.publish(
            "trade.fill",
            {
                "order_id": order.order_id,
                "status": str(order.status),
                "filled_quantity": str(order.filled_quantity),
                "avg_fill_price": str(order.avg_fill_price),
                "instance_id": order.instance_id,
                # R-23.4：补全合约/品种/开平/方向/本笔量，供策略运行时识别
                # 未登记 order_id 的手动/外部平仓；随后 **fill 覆盖（值一致）。
                "contract": str(fill.get("contract") or order.contract),
                "symbol": order.symbol,
                "direction": str(fill.get("direction") or order.direction),
                "offset": str(fill.get("offset") or order.offset),
                "quantity": str(fill.get("quantity", order.quantity)),
                "trade_id": str(fill.get("trade_id") or ""),
                "stop_loss_price": (
                    str(self._protective.get(order.order_id, {}).get("stop_loss_price"))
                    if self._protective.get(order.order_id, {}).get("stop_loss_price") is not None
                    else None
                ),
                "take_profit_price": (
                    str(self._protective.get(order.order_id, {}).get("take_profit_price"))
                    if self._protective.get(order.order_id, {}).get("take_profit_price") is not None
                    else None
                ),
                "trailing_mode": self._protective.get(order.order_id, {}).get("trailing_mode", "NONE"),
                "trail_distance": (
                    str(self._protective.get(order.order_id, {}).get("trail_distance"))
                    if self._protective.get(order.order_id, {}).get("trail_distance") is not None
                    else None
                ),
                **fill,
            },
        )

    def _on_account(self, payload: dict[str, Any]) -> None:
        """资金快照回报（balance_snapshot 等待它）。

        P2-08：Balance 缺失时保留上次已知值，不用 Available 冒充客户权益。
        """
        self._account = dict(payload)
        balance = payload.get("Balance")
        if balance not in (None, ""):
            self._balance = Decimal(str(balance))
        self._account_waiter.set()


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


def _field_to_dict(field: Any) -> dict[str, Any]:
    """CTP 字段对象 → dict（取所有非私有属性）。"""
    if field is None:
        return {}
    return {k: getattr(field, k) for k in dir(field) if not k.startswith("_") and not callable(getattr(field, k, None))}


__all__ = ["CtpConfig", "CtpMarketData", "CtpTradeGateway", "CtpAccount"]
