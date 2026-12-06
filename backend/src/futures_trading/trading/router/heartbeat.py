"""进程心跳路由（G-01-E1-G）：三 worker 心跳快照。

从 ``trading.py`` 原样迁出 ``GET /heartbeat``，保持 path/method/schema/tags/
operationId 不变。读取 key 与 ProcessBase/strategy_core 写入侧一致：
``{prefix}:proc:{name}:hb``（时间戳，TTL 15s）+ ``:mem``（RSS KB）。
"""

from __future__ import annotations

import redis.asyncio as redis
from fastapi import APIRouter, HTTPException

from .auth import CurrentUser
from .trading_shared import _is_admin

router = APIRouter()


@router.get("/heartbeat")
async def worker_heartbeat(user: CurrentUser) -> dict[str, object]:
    """三 worker 心跳快照。

    key 与 ProcessBase/strategy_core 写入侧一致：
    `{prefix}:proc:{name}:hb`（时间戳，TTL 15s）+ `:mem`（RSS KB）。
    此前误用 `heartbeat:{name}` 导致前端全显离线（实修）。
    """
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="仅管理员可查看全局进程心跳")

    from ...common.settings import settings

    prefix = settings.redis_key_prefix
    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        # M3-e2 起 trade_gateway 成为独立进程（交易出口）——重新纳入监控；
        # 未启用该服务时显示离线属正常
        names = ("md_gateway", "strategy_core", "trade_gateway")
        beats: dict[str, object] = {}
        for name in names:
            ts = await client.get(f"{prefix}:proc:{name}:hb")
            mem = await client.get(f"{prefix}:proc:{name}:mem")
            if ts:
                beats[name] = {"ts": ts, "mem_kb": int(mem) if mem else None}
            else:
                beats[name] = None
    finally:
        await client.close()
    return {"heartbeats": beats}
