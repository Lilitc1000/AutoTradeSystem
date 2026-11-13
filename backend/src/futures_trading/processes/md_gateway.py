"""md_gateway：行情网关进程。

双源（M2-d：两源均已可用）：
- replay：Parquet 历史数据回放（影子模式默认源，不需账号）
- ctp：CTP 实时行情（SimNow 账号就绪后启用，需交易时段才有 tick）

两源输出完全一致（Redis 总线 md.bar.{symbol}），下游 strategy_core 无感知。
CTP 源：连接 → 登录 → 订阅 → tick 聚合 → 发总线（CtpMarketData 封装）。

F80-C1：CTP 行情按“实际引用合约”动态订阅/退订（持仓/策略实例/保护单/
未完成委托/手动查看）。当前 md_gateway 仍是**单账号会话**：只服务启动时
解析到的激活账号；其他账号的请求显式标记 ``session_down``，不共享行情。
账号停用/切换时对旧账号安全退订，持仓/保护单不再有行情时由读端 fail-closed。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime

from ..common.instrument_registry import get_instrument
from ..common.settings import settings
from ..trading.application.ctp_subscription_registry import (
    CtpSubscriptionRegistry,
    SubscriptionPlan,
    normalize_contract,
)
from ..trading.infrastructure.ctp.adapters import CtpConfig, CtpMarketData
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

_INTERVAL_MINUTES = {"min1": 1, "min5": 5, "min15": 15, "day": 1440}
# F80-D：账号行情窗口复查间隔；窗口外每 60s 检查一次，恢复后自动重建 worker。
_SESSION_CHECK_SECONDS = 60
# 窗口关闭日志节流（窗口外可能整夜停留）。
_SESSION_CLOSED_LOG_INTERVAL_SECONDS = 600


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
    """F80-C1：按实际引用合约对齐 CTP 订阅（md_gateway 内单账号）。

    - 周期采集 POSITION/STRATEGY/PROTECTIVE/PENDING_ORDER → 注册表；
    - 注册表给出“应保持订阅”与“宽限到期可退订”；
    - manager 负责状态/能力/控制消息，真正下单/退订走 CtpMarketData；
    - 账号停用/切换：可失效来源移除后，旧账号全部合约安全退订并标记
      session_down（单会话无法继续为旧账号供行情，读端 fail-closed）。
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
    ) -> None:
        self._account_id = int(account_id)
        self._registry = registry
        self._manager = manager
        self._collector = collector
        self._md = market_data
        # F80-C1：bootstrap 合约（--symbols / MD_CTP_BOOTSTRAP_CONTRACTS）是
        # 冷启动/排障用的基线订阅，不进入引用注册表；即使注册表里残留的空引用
        # 已过宽限期，也不得退订它们，否则开盘后行情只短暂存在随即归零。
        self._bootstrap = frozenset(
            normalize_contract(item) for item in bootstrap_contracts if normalize_contract(item)
        )
        self._interval = max(1, int(interval_seconds))
        self._now = now or datetime.now
        self._retired = False
        self._multi_account_warned = False
        # 账号切换被拒（仍有持仓/保护单）的告警限频；避免 15s 同步每轮刷屏。
        self._log_throttled_at: dict[str, float] = {}

    # ---- 周期同步 ----

    async def run(self) -> None:
        while True:
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单轮失败不能杀掉行情网关
                logger.error("CTP 订阅同步失败（%s），下一轮重试", type(exc).__name__, exc_info=True)
            if self._retired:
                return
            await asyncio.sleep(self._interval)

    async def sync_once(self, *, now: datetime | None = None) -> None:
        moment = now or self._now()
        accounts = await self._collector.active_account_ids()
        if accounts is not None:
            if self._account_id not in accounts:
                await self._retire(now=moment)
                return
            if len(accounts) > 1 and not self._multi_account_warned:
                logger.warning(
                    "存在 %d 个激活交易账号，但 md_gateway 当前为单账号会话（account_id=%s）："
                    "其余账号行情标记 session_down，需多会话批次支持",
                    len(accounts),
                    self._account_id,
                )
                self._multi_account_warned = True

        # F80-C1：worker 未就绪时控制指令会被 _send_cmd 丢弃（队列/子进程尚未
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

    # ---- 账号停用/切换 ----

    async def _retire(self, *, now: datetime) -> None:
        """账号停用/切换的安全收敛（单账号会话，不假装支持多账号）。

        硬约束（设计 §8.3/§10.2）：只要仍有 POSITION/PROTECTIVE/PENDING 来源，
        绝不断开旧会话、绝不退订这些合约，也绝不把会话让给新账号——保持旧
        账号行情持续供保护单/对账使用，并显式告警等待人工处理。只有所有
        来源为空时才允许退订并结束本进程（重启后才会切到新账号）。
        """
        if self._retired:
            return
        result = await self._registry.retire_account(self._account_id, now=now)
        if not result.close_session:
            self._refuse_retire_with_open_exposure(result.remaining, now=now)
            return
        self._retired = True
        plan = await self._registry.plan(self._account_id, now=now)
        contracts = sorted(
            set(plan.contracts) | set(result.remaining) | set(self._bootstrap)
        )
        if contracts:
            await self._manager.request_unsubscribe(
                self._account_id,
                contracts,
                reason="ACCOUNT_RETIRED",
                now=now,
            )
            # 单账号会话已不属于该账号：无硬来源时才停止实体订阅；
            # 旧快照由 TTL 过期，读端随后 fail-closed。
            self._md.unsubscribe_contracts(contracts)
        await self._manager.mark_session_down(self._account_id, now=now)
        await self._registry.clear(self._account_id)
        logger.error(
            "交易账号 %s 已停用/切换且无持仓/保护单/挂单：md_gateway 单账号会话"
            "安全退订 %s 个合约；新账号需重启行情网关",
            self._account_id,
            len(contracts),
        )

    def _refuse_retire_with_open_exposure(
        self, remaining: tuple[str, ...], *, now: datetime
    ) -> None:
        """旧账号仍有硬来源：拒绝会话切换，保留旧行情并限频显式告警。"""
        throttle_key = f"ctp-retire-refused:{self._account_id}"
        moment = time.monotonic()
        last = self._log_throttled_at.get(throttle_key)
        if last is not None and moment - last < 300:
            return
        self._log_throttled_at[throttle_key] = moment
        logger.error(
            "交易账号 %s 已停用/切换，但仍有 %d 个合约存在持仓/保护单/未完成委托"
            "（%s）：单账号会话保持旧会话与行情，拒绝切换到新账号，绝不静默退订；"
            "请先处理旧账号风险敞口后再重启 md_gateway。now=%s",
            self._account_id,
            len(remaining),
            list(remaining),
            now.isoformat(),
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
    # F80-D：能力探测的 no_tick/market_closed 也用账号级窗口，避免 7x24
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
    coordinator = _SubscriptionCoordinator(
        account_id=account_id,
        registry=registry,
        manager=manager,
        collector=CtpDemandCollector(DatabaseSourceReader(redis_client=bus.client)),
        market_data=md,
        bootstrap_contracts=bootstrap_contracts,
        interval_seconds=settings.md_ctp_sync_interval_seconds,
    )
    async def _on_tick(contract: str, epoch: int) -> None:
        await manager.on_tick(account_id, contract, epoch=epoch)

    async def _on_session(state: str) -> None:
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


async def _resolve_ctp_config() -> CtpConfig | None:
    """启动期解析当前激活交易账号（含 account_id）；不可用返回 None。

    用独立事件循环执行一次 DB 查询，随后释放全局 async engine：本进程后续
    不再使用数据库，避免连接池绑定已关闭的 loop。凭证不打印。
    """
    import contextlib

    from ..trading.infrastructure.persistence.database import database

    try:
        return await CtpConfig.from_active_account()
    finally:
        with contextlib.suppress(Exception):  # noqa: BLE001 - 仅清理连接池
            await database.dispose()


async def _heartbeat() -> None:
    """CTP 源心跳（CTP 模式不走 ProcessBase，补写同款 key——否则 healthz
    永远显示 md_gateway 离线，前端监控失效）。"""
    import redis.asyncio as redis

    from ..common.settings import settings

    key = f"{settings.redis_key_prefix}:proc:md_gateway:hb"
    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        while True:
            await client.set(key, datetime.now(UTC).isoformat(), ex=15)
            await asyncio.sleep(5)
    finally:
        await client.close()


async def _run_ctp(
    md: CtpMarketData,
    symbols: list[str],
    *,
    profile: CtpSessionProfile = CtpSessionProfile.STANDARD,
    max_runtime_minutes: int = 0,
) -> None:
    """asyncio 部分：运行已创建好的 CtpMarketData（create() 须在主帧先调用）。

    F80-D 账号级窗口门控（``CTP_MD_SESSION_GATE=0`` 可关闭）：

    - 窗口外**不启动 worker**；已在运行则 ``pause()`` 主动停止，避免 CTP 前置
      关闭时每 ~10s 重连刷 4097；
    - 每 60s 复查一次，窗口恢复后 ``resume()`` 重建 worker；worker 按当前
      ``_subscribed``（含窗口外动态追加的合约）自动重新订阅；
    - 窗口判断按账号 profile：``SIMNOW_7X24`` = 16:00–次日 09:00，
      ``STANDARD`` = 通用 ``in_trading_window``。
    """
    logger.info(
        "CtpMarketData 就绪（max_runtime=%d 分钟，0=不限，profile=%s）",
        max_runtime_minutes,
        profile.value,
    )
    heartbeat_task = asyncio.create_task(_heartbeat())
    coordinator = await _build_coordinator(
        md, bootstrap_contracts=symbols, profile=profile
    )
    subscription_tasks: list[asyncio.Task[None]] = []
    if coordinator is not None:
        subscription_tasks = [
            asyncio.create_task(coordinator.run()),
            asyncio.create_task(coordinator.listen_control()),
        ]
    gate_enabled = os.environ.get("CTP_MD_SESSION_GATE", "1") != "0"
    started: float | None = None
    last_closed_log = 0.0
    try:
        while True:
            window_open = not gate_enabled or in_market_session_window(profile, symbols)
            if not window_open:
                paused = await md.pause()
                now = time.monotonic()
                if (
                    last_closed_log == 0.0
                    or now - last_closed_log >= _SESSION_CLOSED_LOG_INTERVAL_SECONDS
                ):
                    logger.info(
                        "账号行情窗口关闭（profile=%s）：CTP md worker %s，%ss 后复查"
                        "（CTP_MD_SESSION_GATE=0 可关闭门控）",
                        profile.value,
                        "已主动停止" if paused else "未启动",
                        _SESSION_CHECK_SECONDS,
                    )
                    last_closed_log = now
                await asyncio.sleep(_SESSION_CHECK_SECONDS)
                continue
            last_closed_log = 0.0
            await md.resume()
            loop = asyncio.get_running_loop()
            if started is None:
                started = loop.time()
            if max_runtime_minutes > 0 and loop.time() - started >= max_runtime_minutes * 60:
                logger.info("到达 max_runtime=%d 分钟，主动退出（守护将重启）", max_runtime_minutes)
                return
            await asyncio.sleep(_SESSION_CHECK_SECONDS)
    finally:
        for task in subscription_tasks:
            task.cancel()
        if subscription_tasks:
            await asyncio.gather(*subscription_tasks, return_exceptions=True)
        heartbeat_task.cancel()
        logger.info("CTP 源退出，stop() ...")
        await md.stop()
        await md.bus.close()
        # 周期采集合约使用过 DB 连接池：退出时显式释放，避免绑定已关闭 loop。
        from ..trading.infrastructure.persistence.database import database  # noqa: PLC0415

        await database.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="行情网关（replay 回放 / ctp 实时）")
    parser.add_argument("--source", default="replay", choices=["replay", "ctp"])
    parser.add_argument("--symbols", default="rb", help="逗号分隔品种（ctp 源用合约代码，如 rb2601）")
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
        # F80-C1：--symbols / MD_CTP_BOOTSTRAP_CONTRACTS 只是冷启动/排障用的
        # 初始订阅；生产期望集合由动态注册表按实际引用注入。compose 暂仍传
        # rb2701（去固定属 C1 部署项，本批不改容器）。
        bootstrap = [
            s.strip() for s in settings.md_ctp_bootstrap_contracts.split(",") if s.strip()
        ]
        contracts = list(dict.fromkeys([*symbols, *bootstrap]))
        # CTP api 创建必须在普通函数帧（main）——SWIG segfault 约束，见 adapters.create
        # F80-A：CTP 行情写 md:ctp:last:{account_id}:{contract}，必须在启动时解析
        # 当前激活交易账号；无 active/DB 失败即 fail-closed（不启动 worker、不写快照），
        # 绝不用 None/0 冒充账号，也不回落 .env（无账号归属）。
        config = asyncio.run(_resolve_ctp_config())
        if config is None:
            logger.error(
                "无可用激活交易账号：CTP 行情源 fail-closed，不启动 CTP worker、不写行情快照"
            )
            return
        logger.info(
            "CTP 源启动: account_id=%s bootstrap_contracts=%s interval=%s",
            config.account_id,
            contracts,
            args.interval,
        )
        # F80-D：行情窗口 profile 来自 active account 的正式账号配置
        # （trade_accounts.ctp_session_profile），不再读环境变量映射；
        # 历史行缺失/未知值由 session_profile_or_default 回落 STANDARD。
        profile = ctp_session_profile_or_default(config.ctp_session_profile)
        logger.info(
            "账号 %s 行情窗口 profile=%s（账号配置）",
            config.account_id,
            profile.value,
        )
        instruments = {c: get_instrument(_symbol_of(c)) for c in contracts}
        md = CtpMarketData.create(
            config,
            MessageBus(),
            instruments,
            interval_minutes=_INTERVAL_MINUTES.get(args.interval, 1),
        )
        md.subscribe(contracts)
        asyncio.run(
            _run_ctp(
                md,
                contracts,
                profile=profile,
                max_runtime_minutes=args.max_runtime_minutes,
            )
        )
        return

    # replay 源懒加载（pandas 链，见模块头说明）
    from ..trading.infrastructure.replay.replay_market_data import replay  # noqa: PLC0415

    for symbol in symbols:
        get_instrument(symbol)  # 注册表校验
    asyncio.run(replay(symbols, args.interval, mode=args.mode, speed=args.speed, start=args.start, end=args.end))


if __name__ == "__main__":
    main()
