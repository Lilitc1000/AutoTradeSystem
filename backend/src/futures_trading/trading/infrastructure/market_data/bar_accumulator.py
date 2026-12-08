"""分钟 K 线积累协程（P1）：md.bar.* → min1 Parquet 增量落盘。

背景：akshare 分钟线接口已失效（2026-10 实测 sina 返回空 DataFrame），
分钟历史改由**实时行情积累**——CTP md_gateway / TQ tq_stream（ATS_TICK_FORMING
开启时每秒）以 min1 聚合发布 md.bar.{symbol}，本协程落盘（ts 去重）；
其余周期（3m/5m/15m/30m/60m/4h）由 market API 从 min1 重采样派生。

只落 final（``final is True``）：forming bar（秒级展示用）不写磁盘，
避免未定稿 OHLCV 污染历史；缺 final 字段按非终态处理（fail-closed）。
``provisional=True``（TQ final 未到时 tick 兜底的暂定终态）同样不落盘，
只服务页面展示；Parquet 只写 TQ final / maintenance build，缺失部分由
backfill 补齐，避免重启后的策略恢复/回测读到暂定末根。

为什么放在 api_dashboard：openctp 的 C++ 扩展与 pandas 的 C 运行时
同进程会 segfault（md_gateway 铁律）——api_dashboard 无 CTP 扩展，
可安全 import pandas；单实例假设下去重写无并发问题。
"""

from __future__ import annotations

import logging
from datetime import datetime

from ....common.settings import persist_bars_enabled
from ..messaging.bus import MessageBus
from .parquet_store import (
    BAR_SOURCE_LEGACY,
    append_bars,
    normalize_bar_source,
    payload_to_bar,
)

logger = logging.getLogger(__name__)


class BarAccumulator:
    """订阅 md.bar.{品种} → min1 Parquet（非 1 分钟周期忽略并提示）。"""

    def __init__(self, bus: MessageBus | None = None, symbols: list[str] | None = None) -> None:
        self._bus = bus or MessageBus()
        self._symbols = symbols or []
        self._warned: set[str] = set()

    async def run(self) -> None:
        if not self._symbols:
            logger.info("无订阅品种，分钟积累协程不启动")
            return
        channels = [f"md.bar.{symbol}" for symbol in self._symbols]
        logger.info("分钟积累协程启动：%s", ",".join(channels))
        try:
            async for channel, payload in self._bus.subscribe(*channels):
                interval = payload.get("interval_minutes")
                try:
                    interval_minutes = int(interval)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if interval_minutes != 1:
                    key = f"{channel}:{interval_minutes}"
                    if key not in self._warned:
                        self._warned.add(key)
                        logger.info("忽略非 1 分钟 bar（%s interval=%s）", channel, interval_minutes)
                    continue
                # 只落 final：秒级 forming 只服务展示，落盘会污染历史 OHLCV；
                # 缺 final 字段（旧发布端/坏消息）按非终态 fail-closed。
                if payload.get("final") is not True:
                    continue
                # provisional（TQ final 未到、tick 兜底的末根）只发布展示：
                # 写盘会让重启后的策略恢复/回测按暂定 OHLCV 决策。
                if payload.get("provisional") is True:
                    continue
                # day 缺首根的 partial forming（open 失真）同样不得落盘。
                if payload.get("partial") is True:
                    continue
                bar = payload_to_bar(payload)
                if bar is None:
                    continue
                # 全周期落盘开关（默认关闭：SimNow 仿真价与真实市场不同基准，
                # 落盘会污染真实历史；接真实行情源后设 ATS_PERSIST_BARS=1 开启，
                # 旧名 ATS_PERSIST_MIN1 仅作兼容回退）
                if not persist_bars_enabled(default=False):
                    continue
                source = normalize_bar_source(payload.get("source"))
                # CTP-B：canonical 落盘只补缺（skip_existing），并带来源列；
                # 磁盘已有同 ts 一律保留原行/来源，发跳过事件供审计。
                skipped: list[str] = []

                def _collect_skipped(
                    stamps: list[datetime], _target: list[str] = skipped
                ) -> None:
                    _target.extend(stamp.isoformat() for stamp in stamps)

                appended = append_bars(
                    [bar],
                    bar.symbol,
                    "min1",
                    skip_existing=True,
                    source=None if source == BAR_SOURCE_LEGACY else source,
                    on_skipped=_collect_skipped,
                )
                if skipped:
                    await self._bus.publish(
                        "md.bar.persist_skipped_existing",
                        {
                            "event": "BAR_PERSIST_SKIPPED_EXISTING",
                            "symbol": bar.symbol,
                            "interval": "min1",
                            "source": source,
                            "skipped": skipped,
                            "count": len(skipped),
                        },
                    )
                if appended:
                    logger.debug("min1 落盘 %s +%d 根", bar.symbol, appended)
        finally:
            await self._bus.close()


__all__ = ["BarAccumulator"]
