"""柜台持仓快照读取（Redis，trade_gateway 写入）。

本文件由 ``trading.application.broker_snapshot`` 原样下沉 kernel：
读取逻辑只依赖 ``common.settings``，属于跨进程 Redis 快照契约，account 运行态
判定与切换预检都通过该实现读取，避免 application 域向上依赖 execution。

口径（F-08/F-10）：

- 快照键存在且 JSON 可解析 → ``available=True``（即使 ``ok=False``，由调用方
  决定是否把 ``ok`` 作为展示/阻断信号）；
- 快照损坏 → ``available=False`` + ``error="corrupt_snapshot"``，绝不返回空
  持仓冒充 BROKER；
- Redis 异常 → ``available=False`` + ``error="redis_unavailable"``；
- 无任何快照 → ``available=False`` / ``ok=False`` / ``error=None``。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from .settings import settings

# 柜台资金快照（只读展示，不参与交易/平仓门禁）：trade_gateway 每次对账成功
# 额外写一份长 TTL 的“最近账户资金”，供非交易时段/柜台断线时展示最后已知值。
BROKER_ACCOUNT_SNAPSHOT_KEY = f"{settings.redis_key_prefix}:trade:account_snapshot"
BROKER_ACCOUNT_SNAPSHOT_TTL_SECONDS = 14 * 24 * 60 * 60

BROKER_SNAPSHOT_CORRUPT = "corrupt_snapshot"
BROKER_SNAPSHOT_REDIS_UNAVAILABLE = "redis_unavailable"
# 与 broker_position_snapshot 的可用性口径一致：trade_gateway 每 60s 刷新，
# Redis TTL 180s；未来 30s 容差用于时钟轻微漂移。
BROKER_SNAPSHOT_MAX_AGE_SECONDS = 180.0
BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS = 30.0


def snapshot_is_fresh(checked_at: str | None, *, now: datetime | None = None) -> bool:
    """``checked_at`` 是否可解析、未过期、未显著超前；缺失一律视为不新鲜。"""
    if not checked_at:
        return False
    try:
        value = datetime.fromisoformat(str(checked_at))
    except (TypeError, ValueError):
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    moment = now or datetime.now(UTC)
    age = (moment - value).total_seconds()
    return -BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS <= age <= BROKER_SNAPSHOT_MAX_AGE_SECONDS


async def read_broker_position_snapshot(
    account_ids: Sequence[int] | None,
) -> tuple[dict[int, list[dict[str, Any]]], str | None, bool, bool, str | None]:
    """读取柜台持仓快照 → ``(rows_by_account, checked_at, ok, available, error)``。

    ``rows_by_account`` 保留每个账号的原始 CTP 持仓行（仅过滤非 dict 行），
    由调用方按各自展示或计数口径解析；``error`` 非空时整批快照不可用，
    调用方不得把空行解释成“无持仓”。
    """
    if not account_ids:
        return {}, None, False, False, None
    import redis.asyncio as redis  # noqa: PLC0415 - 延迟导入 redis，仅本函数建立快照连接时需要

    client = redis.from_url(settings.redis_url, decode_responses=True)
    out: dict[int, list[dict[str, Any]]] = {}
    checked_at: str | None = None
    ok = True
    available = False
    corrupt = False
    try:
        for account_id in account_ids:
            raw = await client.get(f"{settings.redis_key_prefix}:trade:broker_positions:{account_id}")
            if not raw:
                continue
            available = True
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                # 快照存在但内容不可解析：整批快照视为不可用，不返回空持仓。
                corrupt = True
                continue
            checked_at = max(checked_at or "", str(payload.get("checked_at") or "")) or None
            ok = ok and bool(payload.get("ok"))
            out[account_id] = [row for row in (payload.get("positions") or []) if isinstance(row, dict)]
    except Exception:  # noqa: BLE001 - Redis 不可用时由调用方回退本地投影并显式标注
        return {}, None, False, False, BROKER_SNAPSHOT_REDIS_UNAVAILABLE
    finally:
        await client.aclose()
    if corrupt:
        return {}, checked_at, False, False, BROKER_SNAPSHOT_CORRUPT
    return out, checked_at, ok, available, None


__all__ = [
    "BROKER_SNAPSHOT_CORRUPT",
    "BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS",
    "BROKER_SNAPSHOT_MAX_AGE_SECONDS",
    "BROKER_SNAPSHOT_REDIS_UNAVAILABLE",
    "read_broker_position_snapshot",
    "snapshot_is_fresh",
]
