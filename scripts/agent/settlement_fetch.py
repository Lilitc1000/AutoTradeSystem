"""结算单自动拉取运维 CLI（Wave S3-C；docs/agents/settlement-fetch-design.md §11）。

用法::

    python3 scripts/agent/settlement_fetch.py --summary
    python3 scripts/agent/settlement_fetch.py --enqueue <account_id> --day YYYY-MM-DD
    python3 scripts/agent/settlement_fetch.py --retry <job_id>

边界：

- 只做观测与人工干预，复用 ``trading.application.settlement_fetch``；
- ``--retry`` 是 ``EXHAUSTED`` 或 ``NO_NEW_SETTLEMENT`` 的 ``EMPTY`` 作业复活
  的**唯一入口**，成功写 ``audit_log``
  （只含 job/account/trading_day/状态，不含原文/凭证/PII）；
- stdout 只输出 JSON 摘要，日志走 stderr；响应/日志绝不包含结算单原文、
  客户号、密码或 AuthCode（INV-S3-01）。

退出码：0 成功；1 业务拒绝（状态不合法/窗口关闭）；2 参数错误；
3 运行时错误（DB/Redis 不可用等）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("settlement_fetch_cli")


def _ensure_src_on_path() -> None:
    """把 ``backend/src`` 加入 sys.path（允许仓库根直接运行本脚本）。"""
    src = Path(__file__).resolve().parents[2] / "backend" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="结算单自动拉取观测/运维 CLI（不输出原文/凭证/PII）",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--summary",
        action="store_true",
        help="输出作业状态计数/成功率/最近错误码/fetcher 心跳",
    )
    group.add_argument(
        "--enqueue",
        type=int,
        metavar="ACCOUNT_ID",
        help="幂等入队指定账号的结算单拉取作业（trigger=manual）",
    )
    group.add_argument(
        "--retry",
        type=int,
        metavar="JOB_ID",
        help="人工复活 EXHAUSTED 或 NO_NEW_SETTLEMENT 的 EMPTY 作业（唯一入口）",
    )
    parser.add_argument(
        "--day",
        metavar="YYYY-MM-DD",
        help="与 --enqueue 搭配的归属交易日",
    )
    parser.add_argument(
        "--actor",
        default="ops-cli",
        help="审计操作者标识（默认 ops-cli）",
    )
    return parser


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


async def _run_summary() -> int:
    from futures_trading.trading.application import settlement_fetch as jobs

    summary = await jobs.summarize()
    _emit({"summary": summary})
    return 0


async def _run_enqueue(account_id: int, day_text: str | None) -> int:
    from futures_trading.trading.application import settlement_fetch as jobs

    if not day_text:
        logger.error("--enqueue 需要同时提供 --day YYYY-MM-DD")
        return 2
    try:
        day = jobs.normalize_trading_day(day_text)
    except ValueError as exc:
        logger.error("交易日非法：%s", exc)
        return 2
    written = await jobs.enqueue(account_id, day, trigger=jobs.TRIGGER_MANUAL)
    _emit(
        {
            "enqueued": bool(written),
            "account_id": account_id,
            "trading_day": day.isoformat(),
        }
    )
    if not written:
        logger.error(
            "入队未写入：窗口已全部关闭、账号 profile 不支持结算拉取或作业已处于终态"
        )
        return 1
    logger.info(
        "结算单拉取作业已入队 account_id=%s trading_day=%s", account_id, day
    )
    return 0


async def _run_retry(job_id: int, actor: str) -> int:
    from futures_trading.trading.application import settlement_fetch as jobs
    from futures_trading.trading.application.strategy_service import record_audit

    result = await jobs.retry_exhausted(job_id)
    payload: dict[str, Any] = {
        "retried": result.ok,
        "job_id": result.job_id,
        "account_id": result.account_id,
        "trading_day": result.trading_day.isoformat() if result.trading_day else None,
        "previous_status": result.previous_status,
        "reason": result.reason,
        "message": result.message,
    }
    if not result.ok:
        _emit(payload)
        logger.error("人工复活失败：%s", result.message or result.reason)
        return 1
    try:
        await record_audit(
            "settlement.fetch.retry",
            actor,
            {
                "job_id": result.job_id,
                "account_id": result.account_id,
                "trading_day": payload["trading_day"],
                "previous_status": result.previous_status,
            },
        )
        payload["audit_recorded"] = True
    except Exception as exc:  # noqa: BLE001 - 复活已成功，审计失败不误导为未执行
        payload["audit_recorded"] = False
        logger.error("人工复活成功但审计写入失败：%s", exc)
    _emit(payload)
    logger.info(
        "已人工复活结算单拉取作业 job_id=%s account_id=%s trading_day=%s",
        result.job_id,
        result.account_id,
        payload["trading_day"],
    )
    return 0


async def _run(args: argparse.Namespace) -> int:
    if args.summary:
        return await _run_summary()
    if args.enqueue is not None:
        return await _run_enqueue(args.enqueue, args.day)
    return await _run_retry(args.retry, args.actor)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.day and args.enqueue is None:
        parser.error("--day 只能与 --enqueue 一起使用")
    if args.enqueue is not None and args.enqueue <= 0:
        parser.error("--enqueue 需要正整数 account_id")
    if args.retry is not None and args.retry <= 0:
        parser.error("--retry 需要正整数 job_id")

    _ensure_src_on_path()
    from futures_trading.trading.infrastructure.persistence.database import database

    async def _entry() -> int:
        try:
            return await _run(args)
        finally:
            await database.dispose()

    try:
        return asyncio.run(_entry())
    except Exception as exc:  # noqa: BLE001 - CLI 顶层统一转非 0 退出码
        logger.error("结算单拉取运维命令失败：%s", exc)
        return 3


if __name__ == "__main__":
    sys.exit(main())
