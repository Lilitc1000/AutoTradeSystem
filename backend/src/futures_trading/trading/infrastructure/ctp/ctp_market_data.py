"""CTP 行情适配器：worker 生命周期、订阅管理与 latest_bar 端口。

tick/订阅/会话回报的消费逻辑在 ``ctp_market_callbacks.CtpMarketCallbacksMixin``；
仍不发布 canonical ``md.bar``（唯一来源是 tq_stream）。
"""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing
import threading
import time
from collections.abc import Callable, Sequence
from queue import Empty
from typing import Any

from ....common.errors import ValidationError
from ....common.instrument import Instrument
from ....common.instrument_registry import get_instrument
from ....common.market_data_dto import Bar, Tick
from ....common.ports import MarketDataPort
from ..market_data.bar_aggregator import BarAggregator
from .ctp_adapter_types import logger
from .ctp_config import CtpConfig
from .ctp_market_callbacks import CtpMarketCallbacksMixin
from .field_limits import validate_ctp_config
from .worker import READY, run_ctp_worker


class CtpMarketData(CtpMarketCallbacksMixin, MarketDataPort):
    """CTP 行情适配器：worker 回报 → tick/quote 快照（**不发布 canonical md.bar**）。

    （2026-11-16 review）：``md.bar.{symbol}`` 的唯一来源是 ``tq_stream``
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
        # 无 account_id 上下文时只告警一次，避免每 tick 刷屏。
        self._missing_account_warned = False
        # 动态订阅/退订与能力探测（md_gateway 注入）。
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
        # 会话代次：每次 down（断线/暂停/崩溃/停止）递增。TICK 必须
        # 同时满足 ready 且 epoch 与 manager 当前代次一致，防止 down 后
        # 父进程队列残留 TICK 把 capability 写回 verified。
        self._session_epoch = 0
        self._dropped_stale_ticks = 0

    # ---- MarketDataPort ----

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
        """注入能力探测回调（均可为 async 函数）。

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
        """按合约动态订阅；返回本次真正新增的合约。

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
            self._aggregators.setdefault(instrument.symbol, BarAggregator(instrument.symbol, self.interval_minutes))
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

        账号行情窗口恢复后由 md_gateway 调用。worker 子进程按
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
            logger.info("CTP 行情 worker 已（重新）启动，按当前 %d 个合约重订", len(self._subscribed))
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

        不设置 ``_stopping``（与 ``stop()`` 区分），窗口恢复可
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
            # 不 flush/发布 bar：md.bar 唯一源是 tq_stream（不混源）。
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
