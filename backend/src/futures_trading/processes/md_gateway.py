"""md_gateway：行情网关进程。

双源（M2-d：两源均已可用）：
- replay：Parquet 历史数据回放（影子模式默认源，不需账号）
- ctp：CTP 实时行情（SimNow 账号就绪后启用，需交易时段才有 tick）

两源输出完全一致（Redis 总线 md.bar.{symbol}），下游 strategy_core 无感知。
CTP 源：连接 → 登录 → 订阅 → tick 聚合 → 发总线（CtpMarketData 封装）。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from datetime import UTC, datetime

from ..common.instrument_registry import get_instrument
from ..trading.infrastructure.ctp.adapters import CtpConfig, CtpMarketData
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.trading_sessions import in_trading_window
from .base import ProcessBase

logger = logging.getLogger(__name__)

# 注意：replay 源（pandas/pyarrow）不在此处模块级 import——
# 历史：openctp 的 C++ 扩展与 pandas 的 C 运行时同进程曾出现冲突（segfault）。
# 2026-11 Python 3.12 下实测 in-process pandas + openctp md 5/5 正常；
# 保留子进程隔离作为 C++ 崩溃边界，仍建议 ctp 源不主动加载 pandas，
# replay 源在 main() 内懒加载。

_INTERVAL_MINUTES = {"min1": 1, "min5": 5, "min15": 15, "day": 1440}


class MdGateway(ProcessBase):
    name = "md_gateway"

    async def _run(self) -> None:
        self.logger.info("行情网关就绪（--source replay 回放 / ctp 实时行情）")
        while not self.stopped:
            await asyncio.sleep(1)


def _symbol_of(contract: str) -> str:
    """合约代码 → 品种符号（rb2601 → rb；IF2601 → IF）。"""
    return "".join(ch for ch in contract if not ch.isdigit())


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


async def _run_ctp(md: CtpMarketData, symbols: list[str], max_runtime_minutes: int = 0) -> None:
    """asyncio 部分：运行已创建好的 CtpMarketData（create() 须在主帧先调用）。

    休市门控：SimNow 的 CTP 前置在非交易时段会关闭，API 内部每 ~10 秒重连
    并打印 4097。这里在启动 worker 前等待到下一个大概率交易窗口，避免整夜/
    整个周末刷屏；`CTP_MD_SESSION_GATE=0` 可关闭（OpenCTP 7x24 等场景）。
    """
    logger.info("CtpMarketData 就绪（max_runtime=%d 分钟，0=不限）", max_runtime_minutes)
    heartbeat_task = asyncio.create_task(_heartbeat())
    gate = os.environ.get("CTP_MD_SESSION_GATE", "1") != "0"
    try:
        if gate:
            last_log = 0.0
            while not in_trading_window(symbols):
                now = time.monotonic()
                if last_log == 0.0 or now - last_log >= 600:
                    logger.info("非交易时段：暂停 CTP 行情连接（等待开盘；CTP_MD_SESSION_GATE=0 可关闭门控）")
                    last_log = now
                await asyncio.sleep(60)
        await md.run(max_runtime_seconds=max_runtime_minutes * 60)
    finally:
        heartbeat_task.cancel()
        logger.info("CTP 源退出，stop() ...")
        await md.stop()
        await md.bus.close()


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
        # CTP api 创建必须在普通函数帧（main）——SWIG segfault 约束，见 adapters.create
        logger.info("CTP 源启动: contracts=%s interval=%s", symbols, args.interval)
        instruments = {c: get_instrument(_symbol_of(c)) for c in symbols}
        md = CtpMarketData.create(
            CtpConfig.from_settings(),
            MessageBus(),
            instruments,
            interval_minutes=_INTERVAL_MINUTES.get(args.interval, 1),
        )
        md.subscribe(symbols)
        asyncio.run(_run_ctp(md, symbols, max_runtime_minutes=args.max_runtime_minutes))
        return

    # replay 源懒加载（pandas 链，见模块头说明）
    from ..trading.infrastructure.replay.replay_market_data import replay  # noqa: PLC0415

    for symbol in symbols:
        get_instrument(symbol)  # 注册表校验
    asyncio.run(replay(symbols, args.interval, mode=args.mode, speed=args.speed, start=args.start, end=args.end))


if __name__ == "__main__":
    main()
