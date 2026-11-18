"""消息总线：进程间通信（Redis Pub/Sub）。

协议（JSON payload）：
- md.bar.{symbol}    Bar（K 线）。payload 必须携带 `final: bool`：
  - `final=true` 表示该 ts 的 OHLCV 已定稿，策略据此决策；
  - `final=false` 表示 forming bar，只允许更新缓存/展示，不得驱动策略；
  - 缺字段视为非终态（fail-closed）：消费侧不决策并写
    `BAR_SCHEMA_MISSING_FINAL` 观测事件。
  合法重复边界：同 ts 可多次 forming；forming 后 final 触发且仅触发一次决策；
  final 重发内容相同时由消费侧去重吞掉，内容不同则保留首个决策并写
  `BAR_FINAL_CONFLICT` 风险事件（不得二次决策）。
- md.tick.{symbol}   Tick（原始行情，P1 含五档/OHLC/昨收）
- md.quotes.batch    全品种行情汇总（tq_stream 每 200–500ms 一条，内容无变化
  不重发；列表页只订阅这一条频道，详情页仍用 ``md.tick.{symbol}``）
- trade.order        OrderCommand（strategy_core → trade_gateway）
- trade.order.cancel 撤单请求（api_dashboard → trade_gateway；W1-06）
- trade.order.status 订单执行/撤单结果（trade_gateway → api_dashboard / SSE）
- trade.fill         FillReport（trade_gateway → strategy_core / api_dashboard）
- signal.outcome     SignalOutcome（观测：每个信号的最终归宿）
- trade.account      {"account_id","user_id","broker_id"} 激活账号变更（P2 热切换）

行情快照键（F80-A 起按源隔离，禁止双写同一 key）：
- md:last:{symbol}：**仅 tq_stream** 写入的 TQ 快照；
- md:ctp:last:{account_id}:{contract}：**仅 md_gateway** 写入的 CTP 账号级快照。
（pub/sub 只推给在线订阅者，REST 查询需要可读取的最新值。）
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import redis.asyncio as redis

from ....common.settings import settings

# 行情快照保留期：收盘后最后一份 TQ/CTP 快照需保留到下一交易日，供
# ``QuoteQuality.closed`` 展示（周末 + 长假均要覆盖）。
# 注意：**实时性不靠 Redis TTL 判定**——盘中过期由 QuoteSnapshotReader 按
# age（120s 执行 / 600s 展示）判 stale；TTL 只约束 Redis 保留时长。
QUOTE_SNAPSHOT_TTL_SECONDS = 14 * 24 * 3600


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _require_account_id(account_id: int | None) -> int:
    """CTP 快照键必须带合法账号：无账号上下文一律 fail-closed。"""
    if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id <= 0:
        raise ValueError(f"CTP 行情快照必须带合法 account_id，收到 {account_id!r}")
    return account_id


def _require_contract(contract: str | None) -> str:
    """CTP 快照键必须带实际合约（禁止空串/None 生成裸 key）。"""
    if not isinstance(contract, str):
        raise ValueError(f"CTP 行情快照必须带合法 contract，收到 {contract!r}")
    value = contract.strip()
    if not value or len(value) > 64 or ":" in value:
        raise ValueError(f"CTP 行情快照必须带合法 contract，收到 {contract!r}")
    return value


class MessageBus:
    """Redis 发布订阅封装（异步）。"""

    def __init__(self, url: str | None = None, prefix: str | None = None) -> None:
        self.url = url or settings.redis_url
        self.prefix = prefix or settings.redis_key_prefix
        self._client: redis.Redis | None = None

    @property
    def client(self) -> redis.Redis:
        if self._client is None:
            self._client = redis.from_url(self.url, decode_responses=True)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def channel(self, name: str) -> str:
        return f"{self.prefix}:{name}"

    # ---- 发布 ----

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        await self.client.publish(self.channel(channel), _dumps(payload))

    async def publish_tick(self, tick: dict[str, Any]) -> None:
        await self.publish(f"md.tick.{tick['symbol']}", tick)

    async def publish_bar(self, bar: dict[str, Any]) -> None:
        await self.publish(f"md.bar.{bar['symbol']}", bar)

    async def publish_order_command(self, command: dict[str, Any]) -> None:
        await self.publish("trade.order", command)

    async def publish_order_cancel(self, payload: dict[str, Any]) -> None:
        """撤单请求（W1-06）：API 只发总线，trade_gateway 是唯一交易出口。"""
        await self.publish("trade.order.cancel", payload)

    async def publish_outcome(self, outcome: dict[str, Any]) -> None:
        await self.publish("signal.outcome", outcome)

    async def publish_account_change(self, payload: dict[str, Any]) -> None:
        """激活交易账号变更广播——trade_gateway 收到后断线重连新账号（热切换）。"""
        await self.publish("trade.account", payload)

    # ---- 行情快照（P1：REST 可读的实时最新值）----

    async def save_quote_snapshot(self, symbol: str, payload: dict[str, Any]) -> None:
        """写 TQ 行情快照（md:last，保留期见 QUOTE_SNAPSHOT_TTL_SECONDS）。**仅 tq_stream 调用**。

        F80-A：语义收敛为 TQ-only；CTP 必须走 ``save_ctp_quote_snapshot``，
        禁止双写同一 key（后写覆盖先写会丢 pre_settlement/OHLC/盘口）。
        """
        await self.client.set(
            self.channel(f"md:last:{symbol}"), _dumps(payload), ex=QUOTE_SNAPSHOT_TTL_SECONDS
        )

    async def get_quote_snapshot(self, symbol: str) -> dict[str, Any] | None:
        raw = await self.client.get(self.channel(f"md:last:{symbol}"))
        if not raw:
            return None
        try:
            payload: dict[str, Any] = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return payload

    def ctp_quote_key(self, account_id: int, contract: str) -> str:
        """CTP 快照键：``{prefix}:md:ctp:last:{account_id}:{contract}``。

        account_id/contract 非法直接抛 ValueError（调用方 fail-closed），
        绝不用 None/0 生成跨账号共享的裸 key。
        """
        account = _require_account_id(account_id)
        code = _require_contract(contract)
        return self.channel(f"md:ctp:last:{account}:{code}")

    async def save_ctp_quote_snapshot(
        self, account_id: int, contract: str, payload: dict[str, Any]
    ) -> None:
        """写 CTP 账号级行情快照（保留期见 QUOTE_SNAPSHOT_TTL_SECONDS）。**仅 md_gateway 调用**。"""
        await self.client.set(
            self.ctp_quote_key(account_id, contract),
            _dumps(payload),
            ex=QUOTE_SNAPSHOT_TTL_SECONDS,
        )

    async def get_ctp_quote_snapshot(
        self, account_id: int, contract: str
    ) -> dict[str, Any] | None:
        """读指定账号的 CTP 行情快照；key 非法或 JSON 损坏返回 None。"""
        try:
            key = self.ctp_quote_key(account_id, contract)
        except ValueError:
            return None
        raw = await self.client.get(key)
        if not raw:
            return None
        try:
            payload: dict[str, Any] = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return payload

    # ---- 订阅 ----

    async def subscribe(self, *channels: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """订阅频道，产出 (channel, payload)；频道名自动加前缀。"""
        pubsub = self.client.pubsub()
        await pubsub.subscribe(*[self.channel(c) for c in channels])
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                raw = message["data"]
                try:
                    payload = json.loads(raw) if isinstance(raw, str | bytes) else {}
                except json.JSONDecodeError:
                    continue
                yield message["channel"].removeprefix(f"{self.prefix}:"), payload
        finally:
            await pubsub.unsubscribe()
            await pubsub.aclose()


__all__ = ["MessageBus"]
