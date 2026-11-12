"""backtest_worker：后台回测任务执行进程。

- Redis List 队列（LPUSH + BRPOP，FIFO）取 run_id；
- 线程内执行 CPU 密集型回测，主协程继续写心跳/响应停止；
- 进度/取消通过 Redis 独立 key 交换，避免高频写 PG；
- 完成/失败/取消写回 backtest_runs，成交明细写 backtest_trades。
"""

from __future__ import annotations

import asyncio
import traceback

from redis.exceptions import TimeoutError as RedisTimeoutError

from ..trading.application.backtest_service import (
    QUEUE_KEY,
    claim_run,
    enqueue,
    fail_run,
    finish_run,
    mark_cancelled,
    recover_interrupted,
    recover_pending_not_queued,
    run_job,
    run_sandboxed_strategy_job,
)
from ..trading.infrastructure.backtest.engine import BacktestCancelled
from .base import ProcessBase


class BacktestWorker(ProcessBase):
    name = "backtest_worker"

    async def _run(self) -> None:
        assert self._redis is not None
        requeue = await recover_interrupted()
        # F-15：RUNNING 重排后还可能有 PG PENDING 但队列消息丢失的孤儿任务
        # （BRPOP 后崩溃/Redis 重启），启动时一并接管；队列里已有的不重复入队。
        queued = {str(item) for item in await self._redis.lrange(QUEUE_KEY, 0, -1)}
        orphaned = await recover_pending_not_queued(
            queued=queued, skip=set(requeue)
        )
        requeue.extend(orphaned)
        for run_id in requeue:
            await enqueue(run_id)
        if requeue:
            self.logger.warning("发现 %d 个中断任务，已自动重排", len(requeue))
        self.logger.info("回测 worker 就绪，等待 %s", QUEUE_KEY)

        while not self.stopped:
            try:
                item = await self._redis.brpop(QUEUE_KEY, timeout=5)
            except RedisTimeoutError:
                continue
            except Exception as exc:  # noqa: BLE001 - Redis 抖动不退出进程
                self.logger.warning("读取回测队列失败: %s", exc)
                await asyncio.sleep(1)
                continue
            if item is None:
                continue
            run_id = str(item[1])
            try:
                raw = await claim_run(run_id)
            except Exception as exc:  # noqa: BLE001 - DB 抖动不退出进程
                self.logger.warning("任务 %s 领取失败: %s", run_id, exc)
                await asyncio.sleep(1)
                continue
            if raw is None:
                self.logger.info("任务 %s 已被取消或不在 PENDING，跳过", run_id)
                continue
            self.logger.info("开始回测 %s", run_id)
            try:
                if raw.get("strategy_code"):
                    report = await asyncio.to_thread(run_sandboxed_strategy_job, run_id, raw)
                else:
                    report = await asyncio.to_thread(run_job, run_id, raw)
                status = await finish_run(run_id, report)
            except BacktestCancelled:
                try:
                    await mark_cancelled(run_id)
                except Exception as cancel_exc:  # noqa: BLE001 - 状态写回失败也不杀进程
                    self.logger.error("回测 %s 取消状态写回失败: %s", run_id, cancel_exc)
                self.logger.info("回测 %s 已取消", run_id)
            except Exception as exc:  # noqa: BLE001 - 单任务失败不杀进程
                detail = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
                try:
                    await fail_run(run_id, detail)
                except Exception as persist_exc:  # noqa: BLE001 - 状态写回失败也不能杀进程
                    self.logger.error("回测 %s 状态写回失败: %s", run_id, persist_exc)
                self.logger.error("回测 %s 失败: %s", run_id, exc)
            else:
                self.logger.info("回测 %s 完成，状态 %s", run_id, status)


def main() -> None:
    BacktestWorker().run()


if __name__ == "__main__":
    main()
