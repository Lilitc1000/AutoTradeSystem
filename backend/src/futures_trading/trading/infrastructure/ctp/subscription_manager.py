"""CTP 订阅控制通道、订阅状态与能力探测（infrastructure）。

设计口径（docs/features/inventory.md §8.8）：

- ``md:ctp:want:{account_id}``：需求注册表写入的期望引用集合；
- ``md:ctp:subs:{account_id}``：本进程实际订阅状态（无 TTL，显式维护）；
- ``md:ctp:capability:{account_id}:{contract}``：首 tick 能力探测结果（TTL 1h）；
- ``md.ctp.subscribe`` / ``md.ctp.unsubscribe``：控制通道。

硬约束：
- 订阅成功 ≠ 有行情。只有收到合约匹配 tick 才置 ``verified``；首 tick 超时按
  交易时段区分 ``no_tick`` / ``market_closed``；柜台拒绝置 ``denied``；断线
  置 ``session_down``。不得因账号能交易就假设有 CFFEX 等行情权限。
- 单账号会话：``served_account_id`` 之外的请求一律显式 ``session_down``，
  不静默复用其他账号行情（多账号会话暂未支持）。
- 采集失败返回 ``None``，调用方必须跳过本轮更新——绝不能把“没读到”当成
  “来源为空”而触发退订（保护单/持仓硬保留）。
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from ....common.settings import settings
from ....common.subscription_demand import (
    MANUAL_VIEW,
    PENDING_ORDER,
    POSITION,
    PROTECTIVE,
    STRATEGY,
    SubscriptionDelta,
    SubscriptionDemandPort,
)

logger = logging.getLogger(__name__)

SUBSCRIBE_CHANNEL = "md.ctp.subscribe"
UNSUBSCRIBE_CHANNEL = "md.ctp.unsubscribe"

CAPABILITY_TTL_SECONDS = 3600
FIRST_TICK_TIMEOUT_SECONDS = 15
# 控制消息在 worker 未就绪/队列暂不可用时可能丢失；pending/pending_unsub
# 每 30s 重发一次，避免状态永久停在“已请求”。幂等由柜台订阅语义保证。
CONTROL_RESEND_SECONDS = 30

# 与 strategy_service.ACTIVE_STATUSES / risk_protection.ACTIVE_STATUSES
# 保持一致（不导入这些模块：strategy_service 依赖较重，md_gateway 应保持轻量）。
STRATEGY_ACTIVE_STATUSES = ("STARTING", "RECOVERING", "RUNNING")
PROTECTIVE_ACTIVE_STATUSES = ("ARMED", "TRIGGERED", "EXECUTING")
PENDING_ORDER_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL")

CTP_SESSION_UNAVAILABLE = "CTP_SESSION_UNAVAILABLE"
CTP_NO_TICK = "CTP_NO_TICK"
CTP_PERMISSION_DENIED = "CTP_PERMISSION_DENIED"
MARKET_CLOSED = "MARKET_CLOSED"


class SubscriptionState(StrEnum):
    """``md:ctp:subs`` 中的订阅状态（设计 §6.1/§8.3）。"""

    PENDING = "pending"
    SUBSCRIBED = "subscribed"
    DENIED = "denied"
    PENDING_UNSUB = "pending_unsub"
    UNSUBSCRIBED = "unsubscribed"


class Capability(StrEnum):
    """能力探测结果（设计 §8.4）；``unknown`` 表示尚未探测，不假设有行情。"""

    UNKNOWN = "unknown"
    VERIFIED = "verified"
    NO_TICK = "no_tick"
    MARKET_CLOSED = "market_closed"
    DENIED = "denied"
    SESSION_DOWN = "session_down"


_CAPABILITY_REASON: dict[Capability, str] = {
    Capability.VERIFIED: CTP_NO_TICK,
    Capability.NO_TICK: CTP_NO_TICK,
    Capability.MARKET_CLOSED: MARKET_CLOSED,
    Capability.DENIED: CTP_PERMISSION_DENIED,
    Capability.SESSION_DOWN: CTP_SESSION_UNAVAILABLE,
}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


@dataclass(frozen=True)
class SubscriptionStatus:
    """单个合约的订阅 + 探测状态。"""

    state: SubscriptionState = SubscriptionState.PENDING
    capability: Capability = Capability.UNKNOWN
    reason: str | None = None
    since: datetime | None = None
    first_tick_deadline: datetime | None = None
    last_tick_at: datetime | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "capability": self.capability.value,
            "reason": self.reason,
            "since": _iso(self.since),
            "first_tick_deadline": _iso(self.first_tick_deadline),
            "last_tick_at": _iso(self.last_tick_at),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_record(), ensure_ascii=False)

    @classmethod
    def from_record(cls, raw: Mapping[str, Any] | str | None) -> SubscriptionStatus:
        if raw is None:
            return cls()
        if isinstance(raw, str):
            try:
                data: Mapping[str, Any] = json.loads(raw)
            except (TypeError, ValueError):
                return cls()
        else:
            data = raw
        try:
            state = SubscriptionState(str(data.get("state") or "pending"))
        except ValueError:
            state = SubscriptionState.PENDING
        try:
            capability = Capability(str(data.get("capability") or "unknown"))
        except ValueError:
            capability = Capability.UNKNOWN
        return cls(
            state=state,
            capability=capability,
            reason=str(data["reason"]) if data.get("reason") else None,
            since=_parse_time(data.get("since")),
            first_tick_deadline=_parse_time(data.get("first_tick_deadline")),
            last_tick_at=_parse_time(data.get("last_tick_at")),
        )


class SubscriptionClient(Protocol):
    """manager 需要的 Redis 子集（便于单测注入 FakeRedis）。"""

    async def hgetall(self, key: str) -> Mapping[str, Any]: ...

    async def hset(self, key: str, field: str, value: str) -> Any: ...

    async def set(self, key: str, value: str, ex: int | None = None) -> Any: ...

    async def get(self, key: str) -> Any: ...

    async def delete(self, key: str) -> Any: ...


class RedisSubscriptionStore:
    """``md:ctp:want:{account_id}`` 的 Redis hash 实现（仅 md_gateway 写入）。"""

    def __init__(self, client: Any, *, prefix: str | None = None) -> None:
        self._client = client
        self._prefix = prefix or settings.redis_key_prefix

    def key(self, account_id: int) -> str:
        return f"{self._prefix}:md:ctp:want:{int(account_id)}"

    async def load(self, account_id: int) -> dict[str, Mapping[str, Any] | str]:
        raw = await self._client.hgetall(self.key(account_id))
        return dict(raw or {})

    async def save(self, account_id: int, records: Mapping[str, Mapping[str, Any] | str]) -> None:
        key = self.key(account_id)
        await self._client.delete(key)
        if not records:
            return
        mapping = {
            contract: record if isinstance(record, str) else json.dumps(record, ensure_ascii=False)
            for contract, record in records.items()
        }
        await self._client.hset(key, mapping=mapping)

    async def clear(self, account_id: int) -> None:
        await self._client.delete(self.key(account_id))


class CtpSubscriptionManager:
    """控制通道 + 订阅状态 + 首 tick 能力探测。"""

    def __init__(
        self,
        client: SubscriptionClient,
        *,
        served_account_id: int,
        publish: Callable[[str, dict[str, Any]], Any] | None = None,
        prefix: str | None = None,
        first_tick_timeout_seconds: int = FIRST_TICK_TIMEOUT_SECONDS,
        capability_ttl_seconds: int = CAPABILITY_TTL_SECONDS,
        now: Callable[[], datetime] | None = None,
        trading_window: Callable[[Iterable[str]], bool] | None = None,
    ) -> None:
        self._client = client
        self._served_account_id = int(served_account_id)
        self._publish = publish
        self._prefix = prefix or settings.redis_key_prefix
        self._first_tick_timeout = max(1, int(first_tick_timeout_seconds))
        self._capability_ttl = max(1, int(capability_ttl_seconds))
        self._now = now or datetime.now
        if trading_window is None:
            from ..trading_sessions import in_trading_window  # noqa: PLC0415 - 延迟导入交易时段判断，避免模块级循环导入

            trading_window = in_trading_window
        self._trading_window = trading_window
        self._states: dict[int, dict[str, SubscriptionStatus]] = {}
        self._loaded: set[int] = set()
        # 会话代次：down 时由父进程传入/自增；on_tick 拒绝旧代次，
        # 防止断线后队列残留 TICK 把 capability 写回 verified。
        self._session_epochs: dict[int, int] = {}

    # ---- key ----

    def subs_key(self, account_id: int) -> str:
        return f"{self._prefix}:md:ctp:subs:{int(account_id)}"

    def capability_key(self, account_id: int, contract: str) -> str:
        return f"{self._prefix}:md:ctp:capability:{int(account_id)}:{contract}"

    @property
    def served_account_id(self) -> int:
        return self._served_account_id

    def serves(self, account_id: int) -> bool:
        return int(account_id) == self._served_account_id

    def session_epoch(self, account_id: int) -> int:
        """当前会话代次；未记录时为 0（与父进程初始代次一致）。"""
        return self._session_epochs.get(int(account_id), 0)

    # ---- 状态读写 ----

    async def reset_session(
        self,
        account_id: int,
        *,
        contracts: Iterable[str] = (),
        now: datetime | None = None,
    ) -> None:
        """新 worker 会话启动前清空旧订阅状态，并把旧能力置 session_down。

        上次进程的 ``subscribed`` 不代表新 CTP 会话仍然订阅；不清空会让首轮
        ``request_subscribe`` 误以为无需重订，导致动态合约永久无行情。
        旧 capability（可能仍是 verified）必须同步失效，否则新进程首 tick
        前 reader 会拿上一进程的快照继续执行（inventory §8.8）。
        """
        account = int(account_id)
        moment = now or self._now()
        states = await self.states(account)
        codes = set(states)
        for item in contracts:
            code = str(item or "").strip()
            if code:
                codes.add(code)
        await self._client.delete(self.subs_key(account))
        self._states.pop(account, None)
        self._loaded.discard(account)
        if codes:
            status = SubscriptionStatus(
                state=SubscriptionState.PENDING,
                capability=Capability.SESSION_DOWN,
                reason=CTP_SESSION_UNAVAILABLE,
                since=moment,
            )
            for contract in sorted(codes):
                await self._save_capability(account, contract, status)
            logger.info(
                "CTP 会话重置 account=%s：%d 个合约 capability 置 session_down，等待首 tick",
                account,
                len(codes),
            )

    async def states(self, account_id: int) -> dict[str, SubscriptionStatus]:
        account = int(account_id)
        if account not in self._loaded:
            raw = await self._client.hgetall(self.subs_key(account))
            self._states[account] = {
                str(contract): SubscriptionStatus.from_record(record) for contract, record in (raw or {}).items()
            }
            self._loaded.add(account)
        return self._states.setdefault(account, {})

    async def state(self, account_id: int, contract: str) -> SubscriptionStatus | None:
        return (await self.states(account_id)).get(contract)

    async def _save_state(self, account_id: int, contract: str, status: SubscriptionStatus) -> None:
        await self.states(account_id)
        self._states[int(account_id)][contract] = status
        await self._client.hset(self.subs_key(account_id), contract, status.to_json())

    async def _save_capability(self, account_id: int, contract: str, status: SubscriptionStatus) -> None:
        payload = {
            "capability": status.capability.value,
            "reason": status.reason,
            "state": status.state.value,
            "checked_at": _iso(self._now()),
        }
        await self._client.set(
            self.capability_key(account_id, contract),
            json.dumps(payload, ensure_ascii=False),
            ex=self._capability_ttl,
        )

    # ---- 请求与状态迁移 ----

    async def reject_unserved(
        self, account_id: int, contracts: Iterable[str], *, now: datetime | None = None
    ) -> tuple[str, ...]:
        """非本会话账号：只写 capability=session_down，不伪装已订阅。"""
        codes = tuple(dict.fromkeys(str(item) for item in contracts if item))
        if not codes:
            return ()
        moment = now or self._now()
        status = SubscriptionStatus(
            state=SubscriptionState.PENDING,
            capability=Capability.SESSION_DOWN,
            reason=CTP_SESSION_UNAVAILABLE,
            since=moment,
        )
        for contract in codes:
            await self._save_capability(account_id, contract, status)
        logger.warning(
            "CTP 行情请求账号 %s 非当前会话账号 %s：标记 session_down（单账号限制，不共享行情）",
            account_id,
            self._served_account_id,
        )
        return codes

    def _resend_due(self, status: SubscriptionStatus, moment: datetime) -> bool:
        """pending/pending_unsub 是否已到重发间隔（防止控制消息永久丢失）。"""
        return status.since is None or (moment - status.since).total_seconds() >= CONTROL_RESEND_SECONDS

    async def request_subscribe(
        self,
        account_id: int,
        contracts: Iterable[str],
        *,
        reason: str,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """对齐期望订阅；pending 超过重发间隔会再发一次，避免永久丢请求。"""
        moment = now or self._now()
        codes = tuple(dict.fromkeys(str(item) for item in contracts if item))
        if not codes:
            return ()
        if not self.serves(account_id):
            await self.reject_unserved(account_id, codes, now=moment)
            return ()
        states = await self.states(account_id)
        pending: list[str] = []
        for contract in codes:
            current = states.get(contract)
            resend = False
            if current is not None:
                if current.state in (
                    SubscriptionState.SUBSCRIBED,
                    SubscriptionState.DENIED,
                ):
                    # 已订阅/柜台明确拒绝：重复请求无意义。
                    # denied 不自动重试——权限不会因周期重发自愈，避免每轮刷屏；
                    # 人工修正权限后重启 md_gateway 或等会话重建再探测。
                    continue
                if current.state in (
                    SubscriptionState.PENDING,
                    SubscriptionState.PENDING_UNSUB,
                ):
                    if not self._resend_due(current, moment):
                        # 刚发过请求（或刚标记待退订）→ 等重发窗口，避免每轮刷屏。
                        continue
                    # 重发只更新 since；保留 capability/首 tick deadline，
                    # 避免把已判定的 no_tick/market_closed 重新当“未探测”。
                    resend = True
            pending.append(contract)
            if resend and current is not None:
                await self._save_state(
                    account_id,
                    contract,
                    SubscriptionStatus(
                        state=SubscriptionState.PENDING,
                        capability=current.capability,
                        reason=current.reason,
                        since=moment,
                        first_tick_deadline=current.first_tick_deadline,
                        last_tick_at=current.last_tick_at,
                    ),
                )
                continue
            await self._save_state(
                account_id,
                contract,
                SubscriptionStatus(
                    state=SubscriptionState.PENDING,
                    capability=Capability.UNKNOWN,
                    since=moment,
                    first_tick_deadline=moment + timedelta(seconds=self._first_tick_timeout),
                ),
            )
        if pending and self._publish is not None:
            await self._publish(
                SUBSCRIBE_CHANNEL,
                {
                    "account_id": int(account_id),
                    "contracts": pending,
                    "reason": reason,
                    "request_id": uuid.uuid4().hex[:12],
                    "requested_at": _iso(moment),
                },
            )
        if pending:
            logger.info(
                "CTP 订阅请求 account=%s contracts=%s reason=%s",
                account_id,
                pending,
                reason,
            )
        return tuple(pending)

    async def request_unsubscribe(
        self,
        account_id: int,
        contracts: Iterable[str],
        *,
        reason: str,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """宽限到期后发送退订；pending_unsub 到重发窗口会再发，避免永久丢。"""
        moment = now or self._now()
        codes = tuple(dict.fromkeys(str(item) for item in contracts if item))
        if not codes:
            return ()
        if not self.serves(account_id):
            await self.reject_unserved(account_id, codes, now=moment)
            return ()
        states = await self.states(account_id)
        pending: list[str] = []
        for contract in codes:
            current = states.get(contract)
            if current is not None:
                if current.state is SubscriptionState.UNSUBSCRIBED:
                    continue
                if current.state is SubscriptionState.PENDING_UNSUB and not self._resend_due(current, moment):
                    continue
            pending.append(contract)
            await self._save_state(
                account_id,
                contract,
                SubscriptionStatus(
                    state=SubscriptionState.PENDING_UNSUB,
                    capability=current.capability if current is not None else Capability.UNKNOWN,
                    reason=current.reason if current is not None else None,
                    since=moment,
                    last_tick_at=current.last_tick_at if current is not None else None,
                ),
            )
        if pending and self._publish is not None:
            await self._publish(
                UNSUBSCRIBE_CHANNEL,
                {
                    "account_id": int(account_id),
                    "contracts": pending,
                    "reason": reason,
                    "request_id": uuid.uuid4().hex[:12],
                    "requested_at": _iso(moment),
                },
            )
        if pending:
            logger.info(
                "CTP 退订请求 account=%s contracts=%s reason=%s",
                account_id,
                pending,
                reason,
            )
        return tuple(pending)

    async def mark_subscribed(self, account_id: int, contract: str, *, now: datetime | None = None) -> None:
        """收到合约匹配 tick：订阅成立且能力为 verified。"""
        moment = now or self._now()
        status = SubscriptionStatus(
            state=SubscriptionState.SUBSCRIBED,
            capability=Capability.VERIFIED,
            reason=None,
            since=moment,
            last_tick_at=moment,
        )
        await self._save_state(account_id, contract, status)
        await self._save_capability(account_id, contract, status)

    async def on_tick(
        self,
        account_id: int,
        contract: str,
        *,
        epoch: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        """tick 事件入口（contract 必须与请求合约匹配才置 verified）。

        状态已是 subscribed+verified 时只更新内存中的 last_tick_at，不再每
        tick 写 Redis（行情 tick 2-4 笔/秒，写放大没有必要）。

        ``epoch`` 是父进程会话代次：与当前代次不一致的旧会话 tick 直接丢弃，
        绝不能把 ``session_down`` 重新写回 ``verified``。
        """
        if not self.serves(account_id):
            return False
        if epoch is not None and int(epoch) != self.session_epoch(account_id):
            logger.debug(
                "忽略旧会话 tick account=%s contract=%s epoch=%s current=%s",
                account_id,
                contract,
                epoch,
                self.session_epoch(account_id),
            )
            return False
        moment = now or self._now()
        current = await self.state(account_id, contract)
        if (
            current is not None
            and current.state is SubscriptionState.SUBSCRIBED
            and current.capability is Capability.VERIFIED
        ):
            self._states[int(account_id)][contract] = SubscriptionStatus(
                state=current.state,
                capability=current.capability,
                reason=current.reason,
                since=current.since,
                first_tick_deadline=None,
                last_tick_at=moment,
            )
            return True
        await self.mark_subscribed(account_id, contract, now=moment)
        return True

    async def mark_denied(
        self,
        account_id: int,
        contract: str,
        *,
        error_id: int = 0,
        error_msg: str = "",
        now: datetime | None = None,
    ) -> None:
        """柜台明确拒绝订阅：denied + CTP_PERMISSION_DENIED（不假设有权限）。"""
        moment = now or self._now()
        status = SubscriptionStatus(
            state=SubscriptionState.DENIED,
            capability=Capability.DENIED,
            reason=CTP_PERMISSION_DENIED,
            since=moment,
        )
        await self._save_state(account_id, contract, status)
        await self._save_capability(account_id, contract, status)
        logger.warning(
            "CTP 订阅被拒 account=%s contract=%s error_id=%s: %s",
            account_id,
            contract,
            error_id,
            error_msg or "-",
        )

    async def mark_unsubscribed(self, account_id: int, contract: str, *, now: datetime | None = None) -> None:
        moment = now or self._now()
        # 退订后能力回到 unknown：旧快照只由 TTL 自然过期，不能再宣称 verified。
        status = SubscriptionStatus(
            state=SubscriptionState.UNSUBSCRIBED,
            capability=Capability.UNKNOWN,
            reason=None,
            since=moment,
        )
        await self._save_state(account_id, contract, status)
        # capability 键必须同步；只删 subs 会让 reader 继续读 verified。
        await self._save_capability(account_id, contract, status)

    async def mark_unsubscribe_failed(
        self,
        account_id: int,
        contract: str,
        *,
        error_id: int = 0,
        error_msg: str = "",
        now: datetime | None = None,
    ) -> None:
        """退订失败：回到已订阅状态，让下一轮宽限判定重试（不静默丢请求）。"""
        moment = now or self._now()
        current = await self.state(account_id, contract)
        status = SubscriptionStatus(
            state=SubscriptionState.SUBSCRIBED,
            capability=current.capability if current is not None else Capability.UNKNOWN,
            reason=current.reason if current is not None else None,
            since=moment,
            last_tick_at=current.last_tick_at if current is not None else None,
        )
        await self._save_state(account_id, contract, status)
        logger.warning(
            "CTP 退订失败，将在下一轮重试 account=%s contract=%s error_id=%s: %s",
            account_id,
            contract,
            error_id,
            error_msg or "-",
        )

    async def mark_session_down(
        self,
        account_id: int,
        *,
        contracts: Iterable[str] = (),
        epoch: int | None = None,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """会话断线：该账号相关合约 session_down，reader 立即不可用。

        ``contracts`` 用于会话刚重启/注册表尚未建立时仍覆盖旧 capability：
        这些合约只写 capability（不伪造 subs 状态），首 tick 到达后再置
        verified。不能只遍历 subs，否则上一会话残留的 verified 会让旧快照
        在 TTL 内继续可执行。
        """
        moment = now or self._now()
        if epoch is None:
            self._session_epochs[int(account_id)] = self.session_epoch(account_id) + 1
        else:
            self._session_epochs[int(account_id)] = int(epoch)
        states = await self.states(account_id)
        codes = list(states)
        for item in contracts:
            code = str(item or "").strip()
            if code and code not in states and code not in codes:
                codes.append(code)
        affected: list[str] = []
        for contract in codes:
            current = states.get(contract)
            if current is not None and current.state is SubscriptionState.UNSUBSCRIBED:
                continue
            affected.append(contract)
            status = SubscriptionStatus(
                state=current.state if current is not None else SubscriptionState.PENDING,
                capability=Capability.SESSION_DOWN,
                reason=CTP_SESSION_UNAVAILABLE,
                since=moment,
                last_tick_at=current.last_tick_at if current is not None else None,
            )
            if current is not None:
                await self._save_state(account_id, contract, status)
            await self._save_capability(account_id, contract, status)
        if affected:
            logger.warning(
                "CTP 行情会话断线 account=%s：%d 个合约标记 session_down",
                account_id,
                len(affected),
            )
        return tuple(affected)

    async def mark_session_up(
        self,
        account_id: int,
        *,
        epoch: int | None = None,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """重连成功：session_down 的合约回到 pending 并重新开始首 tick 探测。"""
        moment = now or self._now()
        if epoch is not None:
            # 父进程与 manager 的代次必须严格一致；up 不递增，只同步。
            self._session_epochs[int(account_id)] = int(epoch)
        states = await self.states(account_id)
        affected: list[str] = []
        for contract, current in list(states.items()):
            if current.capability is not Capability.SESSION_DOWN:
                continue
            affected.append(contract)
            status = SubscriptionStatus(
                state=SubscriptionState.PENDING,
                capability=Capability.UNKNOWN,
                since=moment,
                first_tick_deadline=moment + timedelta(seconds=self._first_tick_timeout),
                last_tick_at=current.last_tick_at,
            )
            await self._save_state(account_id, contract, status)
            # capability 键必须同步回 unknown：否则 reader 仍读到最后一次
            # session_down，重连后永远恢复不了（或反之残留 verified）。
            await self._save_capability(account_id, contract, status)
        if affected:
            logger.info("CTP 行情会话恢复 account=%s：重新探测 %s", account_id, affected)
        return tuple(affected)

    async def check_probes(self, *, now: datetime | None = None) -> tuple[tuple[int, str, Capability], ...]:
        """首 tick 探测超时：交易时段 no_tick，非交易时段 market_closed。"""
        moment = now or self._now()
        states = await self.states(self._served_account_id)
        results: list[tuple[int, str, Capability]] = []
        for contract, current in list(states.items()):
            if current.state is not SubscriptionState.PENDING:
                continue
            if current.first_tick_deadline is None or moment < current.first_tick_deadline:
                continue
            in_window = bool(self._trading_window([contract]))
            capability = Capability.NO_TICK if in_window else Capability.MARKET_CLOSED
            status = SubscriptionStatus(
                state=SubscriptionState.PENDING,
                capability=capability,
                reason=_CAPABILITY_REASON[capability],
                since=current.since,
                first_tick_deadline=None,
                last_tick_at=current.last_tick_at,
            )
            await self._save_state(self._served_account_id, contract, status)
            await self._save_capability(self._served_account_id, contract, status)
            results.append((self._served_account_id, contract, capability))
            logger.warning(
                "CTP 首 tick 探测超时 account=%s contract=%s capability=%s（不假设有行情）",
                self._served_account_id,
                contract,
                capability.value,
            )
        return tuple(results)


# ---------------------------------------------------------------- 持久来源采集


@dataclass(frozen=True)
class PersistentDemandSnapshot:
    """一轮持久来源采集结果（POSITION/STRATEGY/PROTECTIVE/PENDING_ORDER）。"""

    account_id: int
    position: frozenset[str]
    strategy: frozenset[str]
    protective: frozenset[str]
    pending_order: frozenset[str]

    def by_source(self) -> dict[str, frozenset[str]]:
        return {
            POSITION: self.position,
            STRATEGY: self.strategy,
            PROTECTIVE: self.protective,
            PENDING_ORDER: self.pending_order,
        }

    def all_contracts(self) -> frozenset[str]:
        return frozenset().union(self.position, self.strategy, self.protective, self.pending_order)


class PersistentSourceReader(Protocol):
    """持久来源的只读端口（真实实现见 ``DatabaseSourceReader``）。"""

    async def active_account_ids(self) -> frozenset[int]: ...

    async def broker_position_contracts(self, account_id: int) -> frozenset[str]: ...

    async def local_position_contracts(self, account_id: int) -> frozenset[str]: ...

    async def strategy_contracts(self, account_id: int) -> frozenset[str]: ...

    async def protective_contracts(self, account_id: int) -> frozenset[str]: ...

    async def pending_order_contracts(self, account_id: int) -> frozenset[str]: ...


# TQ 快照主力合约缓存：与 ``main_contract_service.resolve`` 同口径（快照优先、
# 配置兜底），避免 md_gateway 用陈旧 ``main_contracts.json`` 订阅/退订未请求合约。
# C5 现场：配置仍是 ag2612、真实主力已是 ag2702；策略实例停止后宽限期对 ag2612
# 发 REFERENCE_ZERO 退订（本次手工查看只请求了 ag2702）。
_TQ_MAIN_CONTRACT_TTL_SECONDS = 30.0
_TQ_MAIN_CONTRACT_ERROR_COOLDOWN_SECONDS = 60.0
_tq_main_contracts: dict[str, tuple[float, str]] = {}
_tq_main_contract_reader: Any | None = None
_tq_main_contract_error_until = 0.0


def _contract_belongs_to(symbol: str, contract: str) -> bool:
    """合约代码是否属于该品种且月份合法（防快照/配置污染，fail-closed）。"""
    code = str(contract or "").split(".")[-1].strip()
    if not code or not code.upper().startswith(symbol.upper()):
        return False
    digits = code[len(symbol) :]
    if not digits.isdigit() or len(digits) not in (3, 4):
        return False
    return 1 <= int(digits[-2:]) <= 12


def _tq_snapshot_main_contract(symbol: str) -> str:
    """只读 TQ 快照（``md:last:{symbol}``）里的真实主力合约；异常回退配置。"""
    global _tq_main_contract_reader, _tq_main_contract_error_until
    now = time.monotonic()
    cached = _tq_main_contracts.get(symbol)
    if cached is not None and now - cached[0] < _TQ_MAIN_CONTRACT_TTL_SECONDS:
        return cached[1]
    if now < _tq_main_contract_error_until:
        return ""
    if _tq_main_contract_reader is None:
        from ..market_data.quote_reader import QuoteSnapshotReader  # noqa: PLC0415 - 延迟导入 QuoteSnapshotReader，避免行情读端循环依赖

        _tq_main_contract_reader = QuoteSnapshotReader()
    try:
        contract = str(_tq_main_contract_reader.read_tq_contract_sync(symbol) or "").strip()
    except Exception as exc:  # noqa: BLE001 - Redis 故障回退配置，不能拖垮订阅同步
        logger.warning("读取 TQ 快照主力合约失败 symbol=%s: %s", symbol, exc)
        _tq_main_contract_error_until = now + _TQ_MAIN_CONTRACT_ERROR_COOLDOWN_SECONDS
        return ""
    if contract.endswith("9999") or not _contract_belongs_to(symbol, contract):
        contract = ""
    _tq_main_contracts[symbol] = (now, contract)
    return contract


def _configured_main_contract(symbol: str) -> str:
    """读 ``backend/data/main_contracts.json``（离线兜底，不导入 pandas）。"""
    path = Path(__file__).resolve().parents[5] / "data" / "main_contracts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    contracts = data.get("contracts", data) if isinstance(data, dict) else {}
    if not isinstance(contracts, dict):
        return ""
    contract = str(contracts.get(symbol) or "").strip()
    if not contract or contract.endswith("9999"):
        return ""
    return contract


def live_main_contract(symbol: str) -> str:
    """只读 TQ 快照里的真实主力合约（不回退本地配置）；盘前换月检测用。"""
    return _tq_snapshot_main_contract(symbol) or ""


def _default_main_contract(symbol: str) -> str:
    """品种 → 当前主力合约：TQ 快照优先，本地配置兜底（与 REST/trade_gateway 同口径）。

    ``main_contract_service`` 顶层 import pandas；md_gateway 与 openctp 同进程
    时应保持轻量，因此这里直接读同一份快照/配置而不 import 该模块。
    快照/配置都缺失时返回空串，调用方不得用伪合约发起 CTP 订阅。
    """
    return _tq_snapshot_main_contract(symbol) or _configured_main_contract(symbol)


class DatabaseSourceReader:
    """DB/Redis 持久来源读取。

    持仓 = 柜台快照（Redis，trade_gateway 写）+ 本地投影（positions join 实例绑定
    账号）的并集；宁多订阅不漏订阅。任何查询异常向上抛，由 collector 转成 None，
    调用方跳过本轮更新（防止误退订）。
    """

    def __init__(
        self,
        *,
        redis_client: Any | None = None,
        prefix: str | None = None,
        main_contract: Callable[[str], str] | None = None,
    ) -> None:
        self._redis = redis_client
        self._prefix = prefix or settings.redis_key_prefix
        self._main_contract = main_contract or _default_main_contract

    async def _redis_get(self, key: str) -> Any:
        if self._redis is not None:
            return await self._redis.get(key)
        import redis.asyncio as redis  # noqa: PLC0415 - 仅无注入时按需创建

        client = redis.from_url(settings.redis_url, decode_responses=True)
        try:
            return await client.get(key)
        finally:
            await client.aclose()

    async def active_account_ids(self) -> frozenset[int]:
        from sqlalchemy import select  # noqa: PLC0415 - 仅本模块查询需要

        from ..persistence.database import database  # noqa: PLC0415 - 账号查询方法内延迟导入 database，避免模块顶层建立 DB 依赖
        from ..persistence.models import TradeAccount  # noqa: PLC0415 - 账号查询方法内延迟导入 TradeAccount 模型，避免顶层加载 ORM

        async with database.session() as session:
            rows = await session.execute(select(TradeAccount.id).where(TradeAccount.is_active.is_(True)))
            return frozenset(int(value) for value in rows.scalars().all())

    async def broker_position_contracts(self, account_id: int) -> frozenset[str]:
        raw = await self._redis_get(f"{self._prefix}:trade:broker_positions:{int(account_id)}")
        if not raw:
            return frozenset()
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return frozenset()
        rows = payload.get("positions") if isinstance(payload, dict) else None
        if not isinstance(rows, Sequence):
            return frozenset()
        contracts: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            contract = str(row.get("InstrumentID") or "").strip()
            if not contract:
                continue
            try:
                quantity = float(row.get("Position") or 0)
            except (TypeError, ValueError):
                quantity = 0.0
            if quantity > 0:
                contracts.add(contract)
        return frozenset(contracts)

    async def local_position_contracts(self, account_id: int) -> frozenset[str]:
        from sqlalchemy import select  # noqa: PLC0415 - 持仓查询方法内延迟导入 select，避免按需引入 SQLAlchemy

        from ..persistence.database import database  # noqa: PLC0415 - 持仓查询方法内延迟导入 database，避免模块顶层建立 DB 依赖
        from ..persistence.models import Position, StrategyInstance  # noqa: PLC0415 - 持仓查询方法内延迟导入持仓与策略模型，避免顶层加载 ORM

        async with database.session() as session:
            rows = await session.execute(
                select(Position.contract)
                .join(StrategyInstance, Position.instance_id == StrategyInstance.instance_id)
                .where(
                    StrategyInstance.account_id == int(account_id),
                    Position.quantity > 0,
                )
            )
            return frozenset(str(value) for value in rows.scalars().all() if value)

    async def strategy_contracts(self, account_id: int) -> frozenset[str]:
        from sqlalchemy import select  # noqa: PLC0415 - 策略合约查询方法内延迟导入 select，避免按需引入 SQLAlchemy

        from ..persistence.database import database  # noqa: PLC0415 - 策略合约查询方法内延迟导入 database，避免模块顶层建立 DB 依赖
        from ..persistence.models import StrategyInstance  # noqa: PLC0415 - 策略合约查询方法内延迟导入 StrategyInstance 模型，避免顶层加载 ORM

        async with database.session() as session:
            rows = await session.execute(
                select(StrategyInstance.subscriptions).where(
                    StrategyInstance.account_id == int(account_id),
                    StrategyInstance.status.in_(STRATEGY_ACTIVE_STATUSES),
                )
            )
            contracts: set[str] = set()
            for subscriptions in rows.scalars().all():
                if not isinstance(subscriptions, list):
                    continue
                for item in subscriptions:
                    symbol = ""
                    if isinstance(item, str):
                        symbol = item.split("@", 1)[0]
                    elif isinstance(item, dict):
                        symbol = str(item.get("symbol") or "")
                    symbol = symbol.strip()
                    if not symbol:
                        continue
                    contract = self._main_contract(symbol)
                    if contract:
                        contracts.add(contract)
            return frozenset(contracts)

    async def protective_contracts(self, account_id: int) -> frozenset[str]:
        from sqlalchemy import select  # noqa: PLC0415 - 保护单查询方法内延迟导入 select，避免按需引入 SQLAlchemy

        from ..persistence.database import database  # noqa: PLC0415 - 保护单查询方法内延迟导入 database，避免模块顶层建立 DB 依赖
        from ..persistence.models import ProtectiveOrder  # noqa: PLC0415 - 保护单查询方法内延迟导入 ProtectiveOrder 模型，避免顶层加载 ORM

        async with database.session() as session:
            rows = await session.execute(
                select(ProtectiveOrder.contract).where(
                    ProtectiveOrder.account_id == int(account_id),
                    ProtectiveOrder.status.in_(PROTECTIVE_ACTIVE_STATUSES),
                )
            )
            return frozenset(str(value) for value in rows.scalars().all() if value)

    async def pending_order_contracts(self, account_id: int) -> frozenset[str]:
        from sqlalchemy import select  # noqa: PLC0415 - 未完成委托查询内延迟导入 select，避免按需引入 SQLAlchemy

        from ..persistence.database import database  # noqa: PLC0415 - 未完成委托查询内延迟导入 database，避免模块顶层建立 DB 依赖
        from ..persistence.models import Order  # noqa: PLC0415 - 未完成委托查询内延迟导入 Order 模型，避免顶层加载 ORM

        async with database.session() as session:
            rows = await session.execute(
                select(Order.contract).where(
                    Order.account_id == int(account_id),
                    Order.status.in_(PENDING_ORDER_STATUSES),
                )
            )
            return frozenset(str(value) for value in rows.scalars().all() if value)


class CtpDemandCollector:
    """组合持久来源；任何读取失败返回 None（调用方保留既有 want）。"""

    def __init__(self, reader: PersistentSourceReader) -> None:
        self._reader = reader

    async def collect(self, account_id: int) -> PersistentDemandSnapshot | None:
        try:
            position = set(await self._reader.broker_position_contracts(account_id))
            position.update(await self._reader.local_position_contracts(account_id))
            strategy = await self._reader.strategy_contracts(account_id)
            protective = await self._reader.protective_contracts(account_id)
            pending = await self._reader.pending_order_contracts(account_id)
        except Exception as exc:  # noqa: BLE001 - 采集失败必须跳过本轮，不能当成来源为空
            logger.error(
                "CTP 持久订阅来源采集失败（%s）：保留既有 want，本轮不更新",
                type(exc).__name__,
            )
            return None
        return PersistentDemandSnapshot(
            account_id=int(account_id),
            position=frozenset(position),
            strategy=frozenset(strategy),
            protective=frozenset(protective),
            pending_order=frozenset(pending),
        )

    async def active_account_ids(self) -> frozenset[int] | None:
        try:
            return await self._reader.active_account_ids()
        except Exception as exc:  # noqa: BLE001 - 无法判定账号切换时不要误退订
            logger.error(
                "读取激活交易账号失败（%s）：本轮跳过账号切换检查",
                type(exc).__name__,
            )
            return None


async def apply_snapshot(
    registry: SubscriptionDemandPort,
    snapshot: PersistentDemandSnapshot,
    *,
    now: datetime | None = None,
) -> tuple[SubscriptionDelta, ...]:
    """把一轮采集的四个持久来源写入注册表（顺序固定，便于日志/测试）。"""
    deltas: list[SubscriptionDelta] = []
    for source, contracts in (
        (POSITION, snapshot.position),
        (STRATEGY, snapshot.strategy),
        (PROTECTIVE, snapshot.protective),
        (PENDING_ORDER, snapshot.pending_order),
    ):
        deltas.append(await registry.update_source(snapshot.account_id, source, sorted(contracts), now=now))
    return tuple(deltas)


__all__ = [
    "CAPABILITY_TTL_SECONDS",
    "CtpDemandCollector",
    "CtpSubscriptionManager",
    "DatabaseSourceReader",
    "FIRST_TICK_TIMEOUT_SECONDS",
    "MANUAL_VIEW",
    "PENDING_ORDER",
    "POSITION",
    "PROTECTIVE",
    "PersistentDemandSnapshot",
    "PersistentSourceReader",
    "RedisSubscriptionStore",
    "STRATEGY",
    "SUBSCRIBE_CHANNEL",
    "SubscriptionClient",
    "SubscriptionState",
    "SubscriptionStatus",
    "UNSUBSCRIBE_CHANNEL",
    "Capability",
    "apply_snapshot",
]
