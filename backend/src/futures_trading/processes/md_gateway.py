"""md_gateway：行情网关进程。

双源（M2-d：两源均已可用）：
- replay：Parquet 历史数据回放（影子模式默认源，不需账号）→ md.bar.{symbol}
- ctp：CTP 实时行情（SimNow 账号就绪后启用，需交易时段才有 tick）

**canonical bar 的唯一源是 tq_stream**（S3，2026-11-16 review）：CTP 源只发
md.tick.{symbol} + 账号级快照（md:ctp:last），以及 CTP-A 起每账号由
``CtpBarPipeline`` 发布的 **源频道** ``md.bar.ctp.{symbol}`` + MD 健康键
（``md:ctp:health:{account_id}``）。**绝不发布 canonical ``md.bar.{symbol}``、
不写 Parquet、不写 md:last``**；replay 源仅用于影子/验证，不与实盘 TQ bar
同时运行。同 channel 混源会让下游无法区分定稿来源；canonical 仲裁与落盘仍由
tq_stream 单一写者负责（CTP-B 起消费 `md.bar.ctp.*` 做源选择）。
CTP 源：连接 → 登录 → 订阅 → tick → 发总线（CtpMarketData 封装）。

CTP 行情按“实际引用合约”动态订阅/退订（持仓/策略实例/保护单/
未完成委托/手动查看）。

W-MA-C：单进程多账号会话（active ∪ retained）。每个账号独享
``CtpConfig.flow_dir`` / ``CtpMarketData`` worker / ``CtpSubscriptionManager`` /
``CtpSubscriptionRegistry``；账号切换不重建旧会话，retained 账号继续供保护单/
减仓所需行情。运行态由 ``AccountRuntimeRegistry`` 判定；判定失败保留现有会话。
容量受 ``settings.md_max_accounts`` 限制：超限不建新会话、不关旧会话。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from futures_trading.common.risk_severity import RiskSeverity

from ..common.instrument_registry import get_instrument
from ..common.settings import settings
from ..trading.application.market_data import (
    CtpSubscriptionRegistry,
    SubscriptionPlan,
    normalize_contract,
)
from ..trading.infrastructure.ctp.adapters import CtpConfig, CtpMarketData
from ..trading.infrastructure.ctp.ctp_bar_aggregation import CtpBarPipeline
from ..trading.infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
    ctp_session_profile_or_default,
    in_market_session_window,
)
from ..trading.infrastructure.ctp.subscription_manager import (
    SUBSCRIBE_CHANNEL,
    UNSUBSCRIBE_CHANNEL,
    CtpDemandCollector,
    CtpSubscriptionManager,
    DatabaseSourceReader,
    RedisSubscriptionStore,
    apply_snapshot,
)
from ..trading.infrastructure.messaging.bus import MessageBus
from .base import ProcessBase

logger = logging.getLogger(__name__)

# 注意：replay 源（pandas/pyarrow）不在此处模块级 import——
# 历史：openctp 的 C++ 扩展与 pandas 的 C 运行时同进程曾出现冲突（segfault）。
# 2026-11 Python 3.12 下实测 in-process pandas + openctp md 5/5 正常；
# 保留子进程隔离作为 C++ 崩溃边界，仍建议 ctp 源不主动加载 pandas，
# replay 源在 main() 内懒加载。

# 仅用于 CtpMarketData 的 latest_bar 端口聚合（CTP 不发布 canonical md.bar）
_INTERVAL_MINUTES = {"min1": 1, "min5": 5, "min15": 15, "day": 1440}
# 账号行情窗口复查间隔；窗口外每 60s 检查一次，恢复后自动重建 worker。
_SESSION_CHECK_SECONDS = 60

# REDIS-P1：主循环停滞看门狗。主循环正常时每个 interval（默认 15s）推进一次，
# 超过该阈值仍未推进即判定卡死，停止心跳并主动退出，由 compose
# `restart: unless-stopped` 拉起。用环境变量可在不重启其他进程的情况下调整。
_DEFAULT_STALL_TIMEOUT_SECONDS = 180.0
_HEARTBEAT_INTERVAL_SECONDS = 5
_HEARTBEAT_TTL_SECONDS = 15


class MdGateway(ProcessBase):
    name = "md_gateway"

    async def _run(self) -> None:
        self.logger.info("行情网关就绪（--source replay 回放 / ctp 实时行情）")
        while not self.stopped:
            await asyncio.sleep(1)


def _symbol_of(contract: str) -> str:
    """合约代码 → 品种符号（rb2601 → rb；IF2601 → IF）。"""
    return "".join(ch for ch in contract if not ch.isdigit())


class _SubscriptionCoordinator:
    """按实际引用合约对齐单个账号的 CTP 订阅。

    - 周期采集 POSITION/STRATEGY/PROTECTIVE/PENDING_ORDER → 注册表；
    - 注册表给出“应保持订阅”与“宽限到期可退订”；
    - manager 负责状态/能力/控制消息，真正下单/退订走 ``CtpMarketData``；
    - W-MA-C：会话保留/关闭由 ``_MdSessionSupervisor`` 按运行态决定，本类不再
      因账号不再是 active 自行 retire（retained 账号仍需保护单行情）。
    """

    def __init__(
        self,
        *,
        account_id: int,
        registry: CtpSubscriptionRegistry,
        manager: CtpSubscriptionManager,
        collector: CtpDemandCollector,
        market_data: CtpMarketData,
        bootstrap_contracts: Sequence[str] = (),
        interval_seconds: int = 15,
        now: Callable[[], datetime] | None = None,
        bar_pipeline: CtpBarPipeline | None = None,
    ) -> None:
        self._account_id = int(account_id)
        self._registry = registry
        self._manager = manager
        self._collector = collector
        self._md = market_data
        # bootstrap 合约（--symbols / MD_CTP_BOOTSTRAP_CONTRACTS）是
        # 冷启动/排障用的基线订阅，不进入引用注册表；即使注册表里残留的空引用
        # 已过宽限期，也不得退订它们，否则开盘后行情只短暂存在随即归零。
        self._bootstrap = frozenset(
            normalize_contract(item) for item in bootstrap_contracts if normalize_contract(item)
        )
        self._interval = max(1, int(interval_seconds))
        self._now = now or datetime.now
        # CTP-A：每账号 bar 管道（tick→1m/派生→md.bar.ctp.*）+ MD 健康键。
        self._bar_pipeline = bar_pipeline

    @property
    def account_id(self) -> int:
        return self._account_id

    @property
    def bar_pipeline(self) -> CtpBarPipeline | None:
        return self._bar_pipeline

    @property
    def registry(self) -> CtpSubscriptionRegistry:
        return self._registry

    @property
    def manager(self) -> CtpSubscriptionManager:
        return self._manager

    # ---- 周期同步 ----

    async def run(self) -> None:
        while True:
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单轮失败不能杀掉行情网关
                logger.error("CTP 订阅同步失败（%s），下一轮重试", type(exc).__name__, exc_info=True)
            await asyncio.sleep(self._interval)

    async def sync_once(self, *, now: datetime | None = None) -> None:
        moment = now or self._now()

        # worker 未就绪时控制指令会被 _send_cmd 丢弃（队列/子进程尚未
        # 建立），但 manager 已把状态标成 pending_unsub 且不会重发。启动期
        # 先不采集/对齐计划，等 worker 登录后下一轮再同步。
        if not self._md.ready:
            return

        snapshot = await self._collector.collect(self._account_id)
        if snapshot is not None:
            await apply_snapshot(self._registry, snapshot, now=moment)
        # 采集失败也继续按既有引用执行宽限期判定：失败本身不会把引用清零，
        # 只会跳过本轮更新；宽限到期退订仍然有效。
        plan = await self._registry.plan(self._account_id, now=moment)
        await self._apply_plan(plan, now=moment)
        await self._manager.check_probes(now=moment)

    async def _apply_plan(self, plan: SubscriptionPlan, *, now: datetime) -> None:
        # bootstrap 合约由启动时 md.subscribe() 建立并常驻，不参与注册表退订。
        wanted = set(plan.contracts) | self._bootstrap
        if wanted:
            to_request = await self._manager.request_subscribe(
                self._account_id,
                sorted(wanted),
                reason="PERSISTENT",
                now=now,
            )
            if to_request:
                self._md.subscribe_contracts(list(to_request))
        to_unsubscribe = [
            contract for contract in plan.to_unsubscribe if contract not in self._bootstrap
        ]
        if not to_unsubscribe:
            return
        # 注册表可能残留上一会话/历史合约（如 IF2612），但当前 CTP 会话实际
        # 没订阅它。对未订阅合约发退订永远收不到 UNSUBSCRIBE_RESULT，会每
        # 30s 重发并永久 pending——直接视为已退订并清理注册表。
        actual = set(self._md.subscribed_contracts)
        not_subscribed = [contract for contract in to_unsubscribe if contract not in actual]
        if not_subscribed:
            for contract in not_subscribed:
                await self._manager.mark_unsubscribed(self._account_id, contract, now=now)
            await self._registry.acknowledge_unsubscribed(
                self._account_id, not_subscribed
            )
            logger.info(
                "CTP 退订跳过（当前会话未实际订阅）：account=%s contracts=%s",
                self._account_id,
                not_subscribed,
            )
        subscribed_to_cancel = [
            contract for contract in to_unsubscribe if contract in actual
        ]
        if not subscribed_to_cancel:
            return
        to_cancel = await self._manager.request_unsubscribe(
            self._account_id,
            subscribed_to_cancel,
            reason="REFERENCE_ZERO",
            now=now,
        )
        if not to_cancel:
            return
        removed = self._md.unsubscribe_contracts(list(to_cancel))
        # 竞态兜底：manager 已标 pending_unsub 但实体退订未真正移除（例如
        # 中途被其它路径清理）时同样直接收尾，避免永久重发。
        unsent = [contract for contract in to_cancel if contract not in removed]
        if unsent:
            for contract in unsent:
                await self._manager.mark_unsubscribed(self._account_id, contract, now=now)
            await self._registry.acknowledge_unsubscribed(self._account_id, unsent)
            logger.info(
                "CTP 退订未实际发送，直接清理：account=%s contracts=%s",
                self._account_id,
                unsent,
            )

    # ---- 控制通道（外部手动查看/API 请求）----

    async def listen_control(self) -> None:
        bus = self._md.bus
        while True:
            try:
                async for channel, payload in bus.subscribe(SUBSCRIBE_CHANNEL, UNSUBSCRIBE_CHANNEL):
                    await self.handle_message(channel, payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 控制通道断线重连，不退出进程
                logger.warning("CTP 订阅控制通道异常（%s），1s 后重连", type(exc).__name__)
                await asyncio.sleep(1)

    async def handle_message(self, channel: str, payload: dict[str, object]) -> None:
        try:
            account_id = int(payload.get("account_id") or 0)  # type: ignore[call-overload]
        except (TypeError, ValueError):
            return
        raw_contracts = payload.get("contracts")
        contracts = (
            [str(item) for item in raw_contracts if item]
            if isinstance(raw_contracts, (list, tuple))
            else []
        )
        if not contracts:
            return
        if not self._manager.serves(account_id):
            await self._manager.reject_unserved(account_id, contracts)
            return
        reason = str(payload.get("reason") or "CONTROL")
        if channel == SUBSCRIBE_CHANNEL:
            await self._manager.request_subscribe(account_id, contracts, reason=reason)
            self._md.subscribe_contracts(contracts)
        else:
            await self._unsubscribe_control(account_id, contracts, reason=reason)

    async def _unsubscribe_control(
        self, account_id: int, contracts: list[str], *, reason: str
    ) -> None:
        """控制通道退订：未实际订阅的合约直接清理，不发 CTP 退订。"""
        actual = set(self._md.subscribed_contracts)
        not_subscribed = [contract for contract in contracts if contract not in actual]
        if not_subscribed:
            for contract in not_subscribed:
                await self._manager.mark_unsubscribed(account_id, contract)
            await self._registry.acknowledge_unsubscribed(account_id, not_subscribed)
            logger.info(
                "CTP 控制退订跳过（当前会话未实际订阅）：account=%s contracts=%s reason=%s",
                account_id,
                not_subscribed,
                reason,
            )
        subscribed = [contract for contract in contracts if contract in actual]
        if not subscribed:
            return
        to_cancel = await self._manager.request_unsubscribe(
            account_id, subscribed, reason=reason
        )
        if to_cancel:
            self._md.unsubscribe_contracts(list(to_cancel))

    async def on_subscription_result(
        self, contract: str, action: str, ok: bool, error_id: int, error_msg: str
    ) -> None:
        """柜台订阅/退订结果：失败显式记录，退订成功才删除注册表条目。"""
        if action == "subscribe":
            if not ok:
                await self._manager.mark_denied(
                    self._account_id, contract, error_id=error_id, error_msg=error_msg
                )
            return
        if ok:
            await self._manager.mark_unsubscribed(self._account_id, contract)
            await self._registry.acknowledge_unsubscribed(self._account_id, [contract])
        else:
            await self._manager.mark_unsubscribe_failed(
                self._account_id, contract, error_id=error_id, error_msg=error_msg
            )

async def _apply_session_state(
    manager: CtpSubscriptionManager,
    account_id: int,
    state: str,
    *,
    contracts: Iterable[str] = (),
    epoch: int | None = None,
) -> tuple[str, ...]:
    """行情会话断线/恢复（inventory §8.8）：立即改写 capability，读端 fail-closed。

    断线必须优先于快照 TTL（TTL 内仍可能读到最后一笔），恢复后重新探测。
    ``contracts`` 是当前会话订阅集合：即使注册表状态尚未建立，也要把
    capability 覆盖为 session_down，避免上一会话的 verified 继续放行旧快照。
    返回受影响合约（便于测试/日志核对）。
    """
    if state == "down":
        return await manager.mark_session_down(
            account_id, contracts=contracts, epoch=epoch
        )
    if state == "up":
        return await manager.mark_session_up(account_id, epoch=epoch)
    return ()


async def _build_coordinator(
    md: CtpMarketData,
    *,
    bootstrap_contracts: Sequence[str] = (),
    profile: CtpSessionProfile = CtpSessionProfile.STANDARD,
    environment: object = "UNKNOWN",
) -> _SubscriptionCoordinator | None:
    account_id = md.snapshot_account_id
    if account_id is None:
        logger.error("CTP 行情缺少合法 account_id：不启动动态订阅（fail-closed）")
        return None
    bus = md.bus
    registry = CtpSubscriptionRegistry(
        RedisSubscriptionStore(bus.client),
        grace_seconds=settings.md_ctp_unsub_grace_seconds,
        manual_view_ttl_seconds=settings.md_ctp_manual_view_ttl_seconds,
    )
    # 能力探测的 no_tick/market_closed 也用账号级窗口，避免 7x24
    # 账号在 16:00-21:00 有回放行情时被误判为 market_closed。
    def _trading_window(contracts: Iterable[str]) -> bool:
        return in_market_session_window(profile, contracts)

    manager = CtpSubscriptionManager(
        bus.client,
        served_account_id=account_id,
        publish=bus.publish,
        first_tick_timeout_seconds=settings.md_ctp_first_tick_timeout_seconds,
        capability_ttl_seconds=settings.md_ctp_capability_ttl_seconds,
        trading_window=_trading_window,
    )
    # 新 worker 会话没有旧订阅：清空状态并把旧 capability 置 session_down，
    # 首 tick 前旧快照不得执行（不能让上一进程的 verified 残留）。
    await manager.reset_session(account_id, contracts=md.subscribed_contracts)
    # CTP-A：每账号独立 bar 管道，只发 md.bar.ctp.* 与 MD 健康键；不写
    # canonical md.bar / Parquet / md:last（canonical 仍由 tq_stream 唯一发布）。
    # environment/ctp_profile 随账号配置下发：SIM/UNKNOWN 的 canonical_eligible
    # 恒 False，仿真行情只能用于测试/调试，不得进入正式历史。
    pipeline = CtpBarPipeline(
        account_id=account_id,
        publish=bus.publish,
        redis_client=bus.client,
        prefix=settings.redis_key_prefix,
        subscribed_provider=lambda: md.subscribed_contracts,
        epoch_provider=lambda: md.session_epoch,
        first_tick_timeout_seconds=settings.md_ctp_first_tick_timeout_seconds,
        environment=environment,
        ctp_profile=profile.value,
    )
    set_tick_observer = getattr(md, "set_tick_observer", None)
    if set_tick_observer is not None:
        set_tick_observer(pipeline.on_tick)
    coordinator = _SubscriptionCoordinator(
        account_id=account_id,
        registry=registry,
        manager=manager,
        collector=CtpDemandCollector(DatabaseSourceReader(redis_client=bus.client)),
        market_data=md,
        bootstrap_contracts=bootstrap_contracts,
        interval_seconds=settings.md_ctp_sync_interval_seconds,
        bar_pipeline=pipeline,
    )
    async def _on_tick(contract: str, epoch: int) -> None:
        await manager.on_tick(account_id, contract, epoch=epoch)

    async def _on_session(state: str) -> None:
        # 断线先重置 bar 聚合（不把上一会话未完成桶带进新会话），再改 capability。
        pipeline.mark_session(state)
        if state == "down":
            # 健康键必须立即转不健康，不能等 30s TTL 或下一轮 run 循环。
            with contextlib.suppress(Exception):
                await pipeline.write_health()
        await _apply_session_state(
            manager,
            account_id,
            state,
            contracts=md.subscribed_contracts,
            epoch=md.session_epoch,
        )

    md.set_listeners(
        tick=_on_tick,
        subscription=coordinator.on_subscription_result,
        session=_on_session,
    )
    return coordinator


@dataclass
class _MdAccountSession:
    """单个账号的 CTP 行情会话（worker + coordinator + 生命周期状态）。"""

    account_id: int
    profile: CtpSessionProfile
    market_data: Any
    coordinator: _SubscriptionCoordinator | None
    contracts: tuple[str, ...]
    retained: bool = False
    retained_reasons: tuple[str, ...] = ()
    worker_started: bool = False
    last_window_open: bool | None = None
    tasks: list[asyncio.Task[None]] = field(default_factory=list)


class _MdSessionSupervisor:
    """W-MA-C：单进程多账号 CTP 行情会话监督器。

    - ``runtime_provider`` 返回 active ∪ retained 账号配置（失败返回/抛异常时
      保留现有会话）；preset 模式（``runtime_provider=None``）只管理预置会话，
      供单账号兼容入口与单测使用。
    - 每会话独立 flow_dir/worker/manager/registry；账号切换不重建旧会话。
    - 容量 ``max_accounts``：超限不建新会话、不关旧会话，写
      ``MD_SESSION_CAPACITY`` 风险事件。
    """

    def __init__(
        self,
        *,
        bootstrap_contracts: Sequence[str] = (),
        max_accounts: int | None = None,
        interval_seconds: int | None = None,
        runtime_provider: Callable[[], Awaitable[list[dict[str, Any]] | None]] | None = None,
        market_factory: Callable[..., Any] | None = None,
        coordinator_factory: Callable[..., Awaitable[Any]] | None = None,
        config_factory: Callable[[dict[str, Any]], CtpConfig] | None = None,
        risk_sink: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        control_bus: Any | None = None,
        clock: Callable[[], float] | None = None,
        stall_timeout_seconds: float | None = None,
    ) -> None:
        self._bootstrap = tuple(
            normalize_contract(item) for item in bootstrap_contracts if normalize_contract(item)
        )
        self._max_accounts = max(1, int(max_accounts or settings.md_max_accounts))
        self._interval = max(1, int(interval_seconds or settings.md_ctp_sync_interval_seconds))
        self._runtime_provider = runtime_provider
        self._market_factory = market_factory or CtpMarketData.create
        self._coordinator_factory = coordinator_factory or _build_coordinator
        self._config_factory = config_factory or self._build_config
        self._risk_sink = risk_sink or self._persist_risk_event
        self._control_bus = control_bus
        # 可注入时钟（默认事件循环时钟），仅用于单测驱动有效行情时间累计。
        self._clock = clock
        # 主循环看门狗阈值（秒）：<=0 关闭看门狗（仅排障用）。
        # 优先级：显式参数 > 环境变量 > 默认值；非法环境变量回退默认，不阻塞启动。
        self._stall_timeout = (
            _DEFAULT_STALL_TIMEOUT_SECONDS
            if stall_timeout_seconds is None
            else float(stall_timeout_seconds)
        )
        if stall_timeout_seconds is None:
            raw = os.environ.get("MD_GATEWAY_STALL_TIMEOUT_SECONDS")
            if raw not in (None, ""):
                try:
                    self._stall_timeout = float(raw)
                except ValueError:
                    logger.warning(
                        "MD_GATEWAY_STALL_TIMEOUT_SECONDS=%r 非数字，使用默认 %.0fs",
                        raw,
                        _DEFAULT_STALL_TIMEOUT_SECONDS,
                    )
        self._last_progress: float = 0.0
        self._reject_manager: CtpSubscriptionManager | None = None
        self._capacity_logged: set[int] = set()
        self._sessions: dict[int, _MdAccountSession] = {}

    @property
    def sessions(self) -> dict[int, _MdAccountSession]:
        return self._sessions

    # ---- 会话生命周期 ----

    async def sync_once(self, *, now: datetime | None = None) -> None:
        """按运行态增删会话；判定失败/异常时保留现有会话（fail-safe）。"""
        if self._runtime_provider is None:
            return
        moment = now or datetime.now()
        try:
            configs = await self._runtime_provider()
        except Exception as exc:  # noqa: BLE001 - 判定失败必须保留现有会话
            logger.warning("行情账号运行态判定失败，保留现有会话：%s", exc)
            return
        if configs is None:
            return
        runtime = {int(item["account_id"]): item for item in configs}
        for account_id in list(self._sessions):
            if account_id not in runtime:
                await self.close_session(account_id, now=moment)
        for account_id, item in runtime.items():
            session = self._sessions.get(account_id)
            if session is not None:
                # 切换/回切只更新权限标记，不重建 worker（旧会话连续行情）。
                session.retained = not bool(item.get("is_active", True))
                session.retained_reasons = tuple(item.get("retained_reasons") or ())
                self._capacity_logged.discard(account_id)
                continue
            if len(self._sessions) >= self._max_accounts:
                await self._report_capacity(account_id, len(self._sessions))
                continue
            await self.start_session(item)

    async def start_session(self, item: dict[str, Any]) -> bool:
        """为一个账号建立独立会话；单账号失败不影响其他账号。"""
        account_id = int(item["account_id"])
        if account_id in self._sessions:
            return True
        if len(self._sessions) >= self._max_accounts:
            await self._report_capacity(account_id, len(self._sessions))
            return False
        profile = ctp_session_profile_or_default(item.get("ctp_session_profile"))
        try:
            config = self._config_factory(item)
            config.validate("md")
        except Exception as exc:  # noqa: BLE001 - 单账号配置错误跳过，不拖垮其他账号
            logger.error("行情会话配置非法 account=%s：%s", account_id, exc)
            return False
        instruments: dict[str, Any] = {}
        for contract in self._bootstrap:
            try:
                instruments[contract] = get_instrument(_symbol_of(contract))
            except (KeyError, ValueError):
                logger.warning("行情 bootstrap 合约未注册，跳过：%s", contract)
        try:
            market_data = self._market_factory(
                config,
                MessageBus(),
                instruments,
                interval_minutes=_INTERVAL_MINUTES["min1"],
            )
            market_data.subscribe(list(self._bootstrap))
            coordinator = await self._coordinator_factory(
                market_data,
                bootstrap_contracts=self._bootstrap,
                profile=profile,
                environment=item.get("environment"),
            )
        except Exception as exc:  # noqa: BLE001 - 单账号失败隔离
            logger.error("行情会话创建失败 account=%s：%s", account_id, exc)
            return False
        session = _MdAccountSession(
            account_id=account_id,
            profile=profile,
            market_data=market_data,
            coordinator=coordinator,
            contracts=tuple(self._bootstrap),
            retained=not bool(item.get("is_active", True)),
            retained_reasons=tuple(item.get("retained_reasons") or ()),
        )
        if coordinator is not None:
            session.tasks.append(
                asyncio.create_task(coordinator.run(), name=f"md-subs-{account_id}")
            )
            if coordinator.bar_pipeline is not None:
                session.tasks.append(
                    asyncio.create_task(
                        coordinator.bar_pipeline.run(), name=f"md-bars-{account_id}"
                    )
                )
        self._sessions[account_id] = session
        self._capacity_logged.discard(account_id)
        logger.info(
            "行情会话已建立 account=%s profile=%s retained=%s contracts=%s",
            account_id,
            profile.value,
            session.retained,
            list(self._bootstrap),
        )
        return True

    async def close_session(self, account_id: int, *, now: datetime | None = None) -> bool:
        """关闭会话前再由注册表确认无硬来源；仍有剩余时保留并告警。"""
        session = self._sessions.get(account_id)
        if session is None:
            return True
        moment = now or datetime.now()
        contracts = set(self._bootstrap) | set(session.contracts)
        if session.coordinator is not None:
            result = await session.coordinator.registry.retire_account(account_id, now=moment)
            if not result.close_session:
                logger.error(
                    "行情账号 %s 运行态判定为关闭，但注册表仍有 %d 个硬来源（%s）："
                    "保留会话（fail-safe）",
                    account_id,
                    len(result.remaining),
                    list(result.remaining),
                )
                return False
            plan = await session.coordinator.registry.plan(account_id, now=moment)
            contracts |= set(plan.contracts) | set(result.remaining)
            if contracts:
                await session.coordinator.manager.request_unsubscribe(
                    account_id,
                    sorted(contracts),
                    reason="ACCOUNT_RETIRED",
                    now=moment,
                )
                session.market_data.unsubscribe_contracts(sorted(contracts))
            await session.coordinator.manager.mark_session_down(account_id, now=moment)
            await session.coordinator.registry.clear(account_id)
        # 会话关闭先置 MD 健康不健康并重置 bar 聚合，避免 30s TTL 内残留 md_ready。
        pipeline = session.coordinator.bar_pipeline if session.coordinator is not None else None
        if pipeline is not None:
            pipeline.mark_session("down", now=moment)
            with contextlib.suppress(Exception):
                await pipeline.write_health(now=moment)
        for task in session.tasks:
            task.cancel()
        if session.tasks:
            await asyncio.gather(*session.tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await session.market_data.stop()
        with contextlib.suppress(Exception):
            await session.market_data.bus.close()
        self._sessions.pop(account_id, None)
        logger.info(
            "行情会话已关闭 account=%s（retained=false，退订 %d 个合约）",
            account_id,
            len(contracts),
        )
        return True

    async def close_all(self) -> None:
        for account_id in list(self._sessions):
            await self.close_session(account_id)

    # ---- 窗口门控（每账号独立 profile）----

    async def _window_contracts(self, session: _MdAccountSession) -> tuple[set[str], bool]:
        """窗口判定用的合约集合（bootstrap ∪ 已订阅 ∪ 注册表 want）。

        无 bootstrap 时若只看启动合约，夜盘会被误判为窗口关闭，worker 永不
        登录，动态 want（持仓/手动查看）也永远下发不了。第二个返回值表示
        注册表是否可读：不可读时调用方不得凭不完整集合停掉已启动的 worker。
        """
        contracts = set(self._bootstrap) | set(session.contracts)
        contracts |= set(getattr(session.market_data, "subscribed_contracts", ()) or ())
        if session.coordinator is None:
            return contracts, True
        try:
            plan = await session.coordinator.registry.plan(session.account_id)
        except Exception as exc:  # noqa: BLE001 - 注册表不可读只影响窗口判定，不拖垮网关
            logger.warning(
                "行情窗口判定读取订阅注册表失败 account=%s：%s",
                session.account_id,
                exc,
            )
            return contracts, False
        contracts |= set(plan.contracts)
        return contracts, True

    def _runtime_state(self) -> tuple[bool, bool]:
        """返回 (是否存在打开的行情窗口, 是否存在真正收到行情的会话)。

        ``active time`` 只在“窗口打开且当前会话已收到过行情首 tick”时累计。
        ``market_data.ready`` 只表示 worker 已登录就绪，不代表已经有行情
        （节假日 CTP 可能登录成功但无 tick）；因此优先使用
        ``bar_pipeline.health_payload()["first_tick_ok"]``（会话 down 时该值
        为 False），只有测试/单账号兼容路径没有 pipeline 时才回退到 ready。
        始终要求 ``worker_started``，避免未启动会话被算入。
        """
        any_window_open = False
        any_ready_session = False
        for session in self._sessions.values():
            if session.last_window_open is True:
                any_window_open = True
            if session.worker_started and self._session_has_first_tick(session):
                any_ready_session = True
        return any_window_open, any_ready_session

    @staticmethod
    def _session_has_first_tick(session: _MdAccountSession) -> bool:
        """当前会话是否已收到行情首 tick；无 bar_pipeline 时回退登录就绪。"""
        coordinator = session.coordinator
        pipeline = (
            getattr(coordinator, "bar_pipeline", None) if coordinator is not None else None
        )
        if pipeline is None:
            return bool(getattr(session.market_data, "ready", False))
        try:
            return bool(pipeline.health_payload().get("first_tick_ok", False))
        except Exception as exc:  # noqa: BLE001 - 健康读取失败不得拖垮主循环
            logger.warning(
                "读取行情首 tick 健康失败 account=%s：%s",
                session.account_id,
                exc,
            )
            return False

    async def gate_windows(self) -> None:
        gate_enabled = os.environ.get("CTP_MD_SESSION_GATE", "1") != "0"
        for session in list(self._sessions.values()):
            contracts, registry_readable = await self._window_contracts(session)
            if not registry_readable and session.worker_started:
                # 注册表暂不可读不是“窗口关闭”：保留已建立会话，下一轮复查。
                session.last_window_open = True
                continue
            window_open = not gate_enabled or in_market_session_window(
                session.profile, contracts
            )
            if window_open:
                if not session.worker_started:
                    await session.market_data.resume()
                    session.worker_started = True
                session.last_window_open = True
                continue
            # 首次窗口外也调用 pause()（worker 可能由上次进程遗留），之后不重复。
            if session.last_window_open is not False:
                await session.market_data.pause()
                logger.info(
                    "行情账号 %s 窗口关闭（profile=%s）：worker 已暂停，%ss 后复查",
                    session.account_id,
                    session.profile.value,
                    _SESSION_CHECK_SECONDS,
                )
            session.worker_started = False
            session.last_window_open = False

    # ---- 控制通道（全局单监听，按 account_id 分发）----

    async def listen_control(self) -> None:
        bus = self._control_bus or MessageBus()
        while True:
            try:
                async for channel, payload in bus.subscribe(
                    SUBSCRIBE_CHANNEL, UNSUBSCRIBE_CHANNEL
                ):
                    await self.handle_control(channel, payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 控制通道断线重连
                logger.warning("CTP 订阅控制通道异常（%s），1s 后重连", type(exc).__name__)
                await asyncio.sleep(1)

    async def handle_control(self, channel: str, payload: dict[str, Any]) -> None:
        try:
            account_id = int(payload.get("account_id") or 0)
        except (TypeError, ValueError):
            return
        raw_contracts = payload.get("contracts")
        contracts = (
            [str(item) for item in raw_contracts if item]
            if isinstance(raw_contracts, (list, tuple))
            else []
        )
        if not contracts:
            return
        session = self._sessions.get(account_id)
        if session is None or session.coordinator is None:
            await self._reject_unserved(account_id, contracts)
            return
        await session.coordinator.handle_message(channel, payload)

    async def _reject_unserved(self, account_id: int, contracts: list[str]) -> None:
        if self._reject_manager is None:
            bus = self._control_bus
            client = getattr(bus, "client", None)
            if client is None:
                return
            self._reject_manager = CtpSubscriptionManager(
                client, served_account_id=-1
            )
        await self._reject_manager.reject_unserved(account_id, contracts)

    # ---- 主循环 ----

    async def run(self, *, max_runtime_minutes: int = 0) -> None:
        loop = asyncio.get_running_loop()
        # REDIS-P1：心跳 task 同时承担主循环看门狗。progress 由主循环每轮推进；
        # 停滞超过阈值即停写心跳并退出（详见 _heartbeat docstring）。
        self._last_progress = loop.time()
        heartbeat_task = asyncio.create_task(
            _heartbeat(
                progress=lambda: self._last_progress,
                stall_timeout_seconds=self._stall_timeout,
            )
        )
        control_task: asyncio.Task[None] | None = None
        if self._runtime_provider is not None:
            control_task = asyncio.create_task(self.listen_control(), name="md-control")
        clock = self._clock or loop.time
        last_loop_time: float | None = None
        # 注意：active_seconds 是“有效行情时间”，不是进程 wall-clock。
        # 只在窗口打开且至少一个会话已收到行情首 tick 时累计；周末/节假日/
        # 登录成功但无 tick 不累计，因此进程可长期运行而不产生 2 小时空转重启日志。
        active_seconds = 0.0
        # 到期后不立即退出：窗口仍开时继续供行情，等全部窗口关闭再主动退出。
        restart_due = False
        try:
            while True:
                if self._runtime_provider is not None:
                    await self.sync_once()
                await self.gate_windows()
                # 与 gate_windows 同步读取，避免运行中切换开关后两处判断不一致。
                gate_enabled = os.environ.get("CTP_MD_SESSION_GATE", "1") != "0"
                now = clock()
                # 第一轮没有上一轮时间，不能把启动前的时长算进 active time。
                if last_loop_time is not None and max_runtime_minutes > 0:
                    delta = max(0.0, now - last_loop_time)
                    if not gate_enabled:
                        # gate 被显式关闭时无法可靠判断窗口，退化为 wall-clock
                        # 计时并到点退出，避免永远不退出。
                        active_seconds += delta
                    else:
                        any_window_open, any_ready_session = self._runtime_state()
                        if any_window_open and any_ready_session:
                            active_seconds += delta
                last_loop_time = now
                if max_runtime_minutes > 0:
                    limit_seconds = max_runtime_minutes * 60
                    if not restart_due and active_seconds >= limit_seconds:
                        restart_due = True
                        if gate_enabled:
                            any_window_open, _ = self._runtime_state()
                            if any_window_open:
                                logger.info(
                                    "到达 max_runtime=%d 分钟有效行情时间，"
                                    "等待全部行情窗口关闭后退出",
                                    max_runtime_minutes,
                                )
                        else:
                            logger.info(
                                "到达 max_runtime=%d 分钟（wall-clock，行情门控已关闭），"
                                "主动退出（守护将重启）",
                                max_runtime_minutes,
                            )
                            return
                    if restart_due and gate_enabled:
                        any_window_open, _ = self._runtime_state()
                        if not any_window_open:
                            logger.info(
                                "行情窗口已关闭，累计有效行情 %.1f 分钟"
                                "（max_runtime=%d），主动退出（守护将重启）",
                                active_seconds / 60,
                                max_runtime_minutes,
                            )
                            return
                # 本轮主循环已完成（同步/门控/计时），喂看门狗后再进入下一轮 sleep。
                self._last_progress = loop.time()
                await asyncio.sleep(self._interval)
        finally:
            if control_task is not None:
                control_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await control_task
            await self.close_all()
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
            logger.info("CTP 源退出，会话已停止")
            from ..trading.infrastructure.persistence.database import database  # noqa: PLC0415

            await database.dispose()

    # ---- 工厂与告警 ----

    @staticmethod
    def _build_config(item: dict[str, Any]) -> CtpConfig:
        account_id = int(item["account_id"])
        return CtpConfig(
            broker_id=str(item.get("broker_id") or ""),
            user_id=str(item.get("user_id") or ""),
            password=str(item.get("password") or ""),
            app_id=str(item.get("app_id") or ""),
            auth_code=str(item.get("auth_code") or ""),
            md_front=str(item.get("md_front") or ""),
            trade_front=str(item.get("trade_front") or ""),
            flow_dir=f"/tmp/futures_ctp_md/{account_id}",
            account_id=account_id,
            ctp_session_profile=str(item.get("ctp_session_profile") or "STANDARD"),
        )

    async def _report_capacity(self, account_id: int, current: int) -> None:
        if account_id in self._capacity_logged:
            return
        self._capacity_logged.add(account_id)
        logger.error(
            "行情会话数已达上限 %d：账号 %s 不启动会话、不关闭旧会话（fail-closed）",
            self._max_accounts,
            account_id,
        )
        await self._risk_sink(
            "MD_SESSION_CAPACITY",
            {
                "account_id": account_id,
                "current_sessions": current,
                "max_accounts": self._max_accounts,
            },
        )

    @staticmethod
    async def _persist_risk_event(rule: str, detail: dict[str, Any]) -> None:
        from ..trading.infrastructure.persistence.database import database  # noqa: PLC0415
        from ..trading.infrastructure.persistence.models import RiskEvent  # noqa: PLC0415

        try:
            async with database.session() as session:
                session.add(
                    RiskEvent(
                        rule=rule,
                        severity=RiskSeverity.HIGH,
                        detail={str(key): str(value) for key, value in detail.items()},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 风险事件失败不影响行情
            logger.warning("行情风险事件落库失败 %s：%s", rule, exc)


async def _load_runtime_configs() -> list[dict[str, Any]]:
    """active ∪ retained 账号配置（含解密的行情凭证）。"""
    from ..trading.application.account import AccountService  # noqa: PLC0415

    return await AccountService().runtime_configs()


async def _heartbeat(
    progress: Callable[[], float] | None = None,
    stall_timeout_seconds: float = _DEFAULT_STALL_TIMEOUT_SECONDS,
) -> None:
    """CTP 源心跳 + 主循环停滞看门狗（REDIS-P1）。

    CTP 模式不走 ProcessBase，需补写同款 key——否则 healthz / 前端监控
    永远显示 md_gateway 离线。健康判定**只有这一个口径**：
    ``{prefix}:proc:md_gateway:hb``。

    自愈边界：
    - Redis 写失败只告警、继续循环：Redis 停机维护恢复后心跳自动续写。
      （此前无 try/except，首个 ConnectionError 会杀死心跳 task，healthz
      永远红、只能手工 restart —— 这正是 REDIS-P1 的根因。）
    - 主循环卡在 await（事件循环仍在运行）时 ``progress`` 不再推进；超过
      ``stall_timeout_seconds`` 即停写心跳并 ``os._exit(1)``，由 compose
      ``restart: unless-stopped`` 拉起。停写后心跳 key 按 TTL 过期，
      healthz 转红，不引入第二套健康判定。
    - 事件循环整体阻塞（同步死循环/原生崩溃）时本看门狗也无法被调度，
      心跳会自然过期；此时只能靠外部巡检/恢复脚本兜底（见 ops.md）。
    """
    import os

    import redis.asyncio as redis

    from ..common.settings import settings

    key = f"{settings.redis_key_prefix}:proc:md_gateway:hb"
    client = redis.from_url(settings.redis_url, decode_responses=True)
    loop = asyncio.get_running_loop()
    try:
        while True:
            if progress is not None and stall_timeout_seconds > 0:
                stalled_for = loop.time() - progress()
                if stalled_for > stall_timeout_seconds:
                    logger.critical(
                        "md_gateway 主循环 %.0fs 未推进（阈值 %.0fs），"
                        "停止心跳并退出，由容器 restart 策略重启",
                        stalled_for,
                        stall_timeout_seconds,
                    )
                    # 不在此处等 Redis 删除（Redis 也是故障面）；进程退出后
                    # 心跳 key 由 TTL 自动过期。os._exit 绕过 finally 是刻意
                    # 的：主循环卡死时不能依赖它配合优雅清理。
                    os._exit(1)
            try:
                await client.set(
                    key,
                    datetime.now(UTC).isoformat(),
                    ex=_HEARTBEAT_TTL_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 - Redis 停机不得杀死心跳
                logger.warning(
                    "md_gateway 心跳写入失败（%s），下次重试", type(exc).__name__
                )
            await asyncio.sleep(_HEARTBEAT_INTERVAL_SECONDS)
    finally:
        with contextlib.suppress(Exception):
            await client.close()


async def _run_ctp(
    md: CtpMarketData,
    symbols: list[str],
    *,
    profile: CtpSessionProfile = CtpSessionProfile.STANDARD,
    max_runtime_minutes: int = 0,
) -> None:
    """单账号兼容入口（测试/手工排障）：用一个预置会话驱动 supervisor。

    生产多账号路径见 ``_run_ctp_multi``。单账号部署行为与旧实现等价：
    一个账号 → 一个会话，窗口外 pause、窗口内 resume，退订/键语义不变。
    本入口没有账号环境信息，bar 管道按 ``UNKNOWN`` fail-closed（源频道照发，
    ``canonical_eligible`` 恒 False），只用于测试/排障，不参与正式历史。
    """
    account_id = int(getattr(md, "snapshot_account_id", None) or 0)
    supervisor = _MdSessionSupervisor(
        bootstrap_contracts=symbols,
        max_accounts=1,
        interval_seconds=_SESSION_CHECK_SECONDS,
        runtime_provider=None,
    )
    session = _MdAccountSession(
        account_id=account_id,
        profile=profile,
        market_data=md,
        coordinator=await _build_coordinator(
            md, bootstrap_contracts=symbols, profile=profile
        ),
        contracts=tuple(symbols),
    )
    if session.coordinator is not None:
        session.tasks.append(
            asyncio.create_task(
                session.coordinator.run(), name=f"md-subs-{account_id}"
            )
        )
        if session.coordinator.bar_pipeline is not None:
            session.tasks.append(
                asyncio.create_task(
                    session.coordinator.bar_pipeline.run(), name=f"md-bars-{account_id}"
                )
            )
    supervisor.sessions[account_id] = session
    await supervisor.run(max_runtime_minutes=max_runtime_minutes)


async def _run_ctp_multi(
    contracts: Sequence[str],
    *,
    max_runtime_minutes: int = 0,
    runtime_provider: Callable[[], Awaitable[list[dict[str, Any]] | None]] | None = None,
) -> None:
    """生产多账号入口：active ∪ retained，各账号独立 CTP md 会话。"""
    provider = runtime_provider or _load_runtime_configs
    supervisor = _MdSessionSupervisor(
        bootstrap_contracts=contracts,
        max_accounts=settings.md_max_accounts,
        runtime_provider=provider,
    )
    try:
        configs = await provider()
    except Exception as exc:  # noqa: BLE001 - 首次查询失败进入重试循环，不退出
        logger.warning("行情账号首次查询失败（%s）：进入重试", type(exc).__name__)
        configs = None
    if configs is not None and not configs:
        logger.error(
            "无可用 active∪retained 交易账号：CTP 行情源 fail-closed，"
            "不启动 CTP worker、不写行情快照"
        )
        from ..trading.infrastructure.persistence.database import database  # noqa: PLC0415

        await database.dispose()
        return
    logger.info(
        "CTP 源启动（多账号 active∪retained）: bootstrap_contracts=%s max_accounts=%d",
        list(contracts),
        settings.md_max_accounts,
    )
    await supervisor.run(max_runtime_minutes=max_runtime_minutes)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="行情网关（replay 回放 / ctp 实时）")
    parser.add_argument("--source", default="replay", choices=["replay", "ctp"])
    parser.add_argument(
        "--symbols",
        default="",
        help="逗号分隔品种/合约（ctp 源留空=完全按动态引用订阅；replay 默认 rb）",
    )
    parser.add_argument("--interval", default="day")
    parser.add_argument(
        "--mode", default="fast", choices=["realtime", "fast"], help="realtime=按 bar 间隔 sleep；fast=尽快（验证用）"
    )
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--start", default=None, help="起始日期 YYYY-MM-DD（含）")
    parser.add_argument("--end", default=None, help="截止日期 YYYY-MM-DD（含）")
    parser.add_argument(
        "--max-runtime-minutes",
        type=int,
        default=120,
        help="ctp 源最大运行分钟数，到时主动退出（守护重启重置内存；0=不限）",
    )
    args = parser.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]

    if args.source == "ctp":
        # --symbols / MD_CTP_BOOTSTRAP_CONTRACTS 只是冷启动/排障用的
        # 可选基线；生产默认不传，期望集合完全由动态注册表按实际引用注入
        # （持仓/策略/保护单/未完成委托/手动查看）。
        bootstrap = [
            s.strip() for s in settings.md_ctp_bootstrap_contracts.split(",") if s.strip()
        ]
        contracts = list(dict.fromkeys([*symbols, *bootstrap]))
        # W-MA-C：多账号 active∪retained；无账号时 _run_ctp_multi fail-closed。
        # CTP api 在各会话 worker 子进程内创建（spawn），不依赖 main 帧。
        asyncio.run(
            _run_ctp_multi(
                contracts,
                max_runtime_minutes=args.max_runtime_minutes,
            )
        )
        return

    # replay 源懒加载（pandas 链，见模块头说明）
    from ..trading.infrastructure.replay.replay_market_data import replay  # noqa: PLC0415

    if not symbols:
        symbols = ["rb"]  # 保持 replay 单品种默认；ctp 源不走这条分支
    for symbol in symbols:
        get_instrument(symbol)  # 注册表校验
    asyncio.run(replay(symbols, args.interval, mode=args.mode, speed=args.speed, start=args.start, end=args.end))


if __name__ == "__main__":
    main()
