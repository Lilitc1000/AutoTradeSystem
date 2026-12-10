"""backtest_worker：后台回测任务执行进程 + 参数扫描消费（S8b）。

- Redis List 队列（LPUSH + BRPOP，FIFO）取回测 ``run_id``；扫描用独立队列
  ``{prefix}:backtest:scan:jobs``，由 ``BacktestScanConsumer`` 在同一进程内
  独立 task 消费；
- 回测与扫描共享**容量 1** 的沙箱执行槽：回测优先——回测队列非空时扫描不抢槽；
  扫描执行中回测仍可 BRPOP，取到任务后等当前扫描完成（延迟上界 = 执行超时）；
- 线程内执行 CPU 密集型回测/扫描，主协程继续写心跳/响应停止；
- 扫描请求/响应走纯协议（``platform/backtest_scan_protocol``），请求只承载
  ``raw + cost_snapshot``；执行超时/关闭由父进程 terminate 沙箱子进程；
- 进度/取消通过 Redis 独立 key 交换，避免高频写 PG；
- 完成/失败/取消写回 backtest_runs，成交明细写 backtest_trades。扫描不写 DB。
"""

from __future__ import annotations

import asyncio
import threading
import traceback
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from redis.exceptions import TimeoutError as RedisTimeoutError

from ..common.settings import settings
from ..trading.application.strategy.backtest.backtest_service import (
    QUEUE_KEY,
    build_job_cost_model,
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
from ..trading.application.strategy.backtest.engine import BacktestCancelled
from ..trading.domain.service.cost_model import cost_model_to_snapshot
from .backtest_scan_consumer import BacktestScanConsumer, ScanRunner
from .base import ProcessBase

# F-15：运行期孤儿巡检周期 + 多 worker 互斥锁。锁 TTL 覆盖一轮巡检，
# 进程崩溃时自然过期；正常完成/失败主动释放，避免与正常入队/取消互抢。
ORPHAN_SWEEP_INTERVAL_SECONDS = 300
ORPHAN_SWEEP_LOCK_SECONDS = 120
ORPHAN_SWEEP_LOCK_KEY = f"{settings.redis_key_prefix}:backtest:orphan_sweep"


class BacktestWorker(ProcessBase):
    name = "backtest_worker"

    def __init__(
        self,
        *,
        scan_runner: ScanRunner | None = None,
        ir_scan_runner: ScanRunner | None = None,
    ) -> None:
        super().__init__()
        # 回测与扫描共享一个沙箱槽（容量 1）：扫描执行中回测等待，回测队列
        # 非空时扫描让位（回测优先），延迟上界 = backtest_scan_exec_timeout_seconds。
        self._sandbox_slot = asyncio.Semaphore(1)
        self._scan_cancel = threading.Event()
        self._scan_consumer = BacktestScanConsumer(
            redis_provider=lambda: self._redis,
            slot=self._sandbox_slot,
            cancel_event=self._scan_cancel,
            logger=self.logger,
            is_stopped=lambda: self.stopped,
            runner=scan_runner,
            ir_runner=ir_scan_runner,
        )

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

        scan_task = asyncio.create_task(
            self._scan_consumer.run(), name="backtest-scan"
        )
        try:
            next_sweep = monotonic() + ORPHAN_SWEEP_INTERVAL_SECONDS
            while not self.stopped:
                # F-15：启动恢复只覆盖进程重启时刻；运行期 Redis 重启/flush 或
                # BRPOP 后异常仍会产生孤儿 PENDING，因此周期巡检复用同一接管逻辑。
                # 巡检异常只告警，不阻塞正常取任务。
                if monotonic() >= next_sweep:
                    await self._sweep_orphans_guarded()
                    next_sweep = monotonic() + ORPHAN_SWEEP_INTERVAL_SECONDS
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
                # 回测优先：若扫描正在执行，等待其完成（受执行超时约束）。
                async with self._sandbox_slot:
                    await self._execute_backtest(run_id, raw)
        finally:
            await self._scan_consumer.stop(scan_task)

    async def _execute_backtest(self, run_id: str, raw: dict[str, Any]) -> None:
        """执行单个回测任务（原主循环执行体，抽出入槽）。"""
        self.logger.info("开始回测 %s", run_id)
        try:
            # A2：经典/IR/CODE 的成本口径统一由 DB profile 冻结；缺 profile
            # 直接抛错 → 任务 FAILED，不静默回退旧 1 tick/10 元。
            cost_model = await build_job_cost_model(raw)
            if raw.get("strategy_code"):
                # bwrap 内不能访问 DB：把纯数据快照随 request 传入，
                # worker 用同一 CostModel 反序列化（禁止沙箱内自造默认值）。
                sandbox_raw = dict(raw)
                sandbox_raw["cost_snapshot"] = cost_model_to_snapshot(cost_model)
                report = await asyncio.to_thread(
                    run_sandboxed_strategy_job, run_id, sandbox_raw
                )
            else:
                report = await asyncio.to_thread(run_job, run_id, raw, cost_model=cost_model)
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

    async def sweep_orphan_pending(
        self, *, now: datetime | None = None
    ) -> list[str]:
        """F-15 运行期巡检：接管 PG PENDING 但队列中无消息的孤儿任务。

        与正常入队/取消/多 worker 的互斥：
        - Redis 短锁保证同一时刻只有一个 worker 巡检（retry_count 只累计一次）；
        - ``recover_pending_not_queued`` 只处理超过宽限期的 PENDING，刚创建、
          正在入队的任务不会被误判；
        - 入队前再读一次队列，取消/正常入队已处理的 run_id 不重复入队。
        """
        assert self._redis is not None
        acquired = await self._redis.set(
            ORPHAN_SWEEP_LOCK_KEY,
            self.name,
            nx=True,
            ex=ORPHAN_SWEEP_LOCK_SECONDS,
        )
        if not acquired:
            return []
        try:
            queued = {
                str(item) for item in await self._redis.lrange(QUEUE_KEY, 0, -1)
            }
            requeue = await recover_pending_not_queued(
                queued=queued,
                now=now or datetime.now(UTC),
                reason="回测 worker 巡检发现未入队 PENDING",
            )
            if not requeue:
                return []
            current = {
                str(item) for item in await self._redis.lrange(QUEUE_KEY, 0, -1)
            }
            pending = [run_id for run_id in requeue if run_id not in current]
            for run_id in pending:
                await enqueue(run_id)
            if pending:
                self.logger.warning(
                    "巡检发现 %d 个孤儿回测任务，已重新入队", len(pending)
                )
            return pending
        finally:
            try:
                await self._redis.delete(ORPHAN_SWEEP_LOCK_KEY)
            except Exception as exc:  # noqa: BLE001 - 释放失败由 TTL 兜底
                self.logger.warning("释放回测孤儿巡检锁失败: %s", exc)

    async def _sweep_orphans_guarded(self) -> None:
        """巡检异常隔离：Redis/DB 抖动不能让 worker 主循环退出。"""
        try:
            await self.sweep_orphan_pending()
        except Exception as exc:  # noqa: BLE001 - 巡检失败不阻塞正常回测
            self.logger.warning("回测孤儿巡检失败: %s", exc)


def main() -> None:
    BacktestWorker().run()


if __name__ == "__main__":
    main()
