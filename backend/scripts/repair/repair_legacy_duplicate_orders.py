"""历史重复订单行一次性修复脚本（P0-4）。

背景：`orders.signal_id` 溢出曾导致人工单提交投影 INSERT 失败，网关重启后
同一柜台订单又被落成 `ctp:{front}:{session}:{ref}` 外部行——本地出现两行，
manual 行缺 OrderRef，对账永久非空。

本脚本只做「补三字段 / 迁移成交 / 标记外部重复行」，**不删除任何
orders/trades/audit_log 行**，可重复执行（幂等）。

用法（app 容器内，仓库根 /workspace）：
    # 1) 先备份 dev DB（在宿主/容器外执行，示例）：
    #    docker compose ... exec -T -e PGPASSWORD=... db \
    #      pg_dump -U autotrade -d autotrade -Fc > /tmp/opencode/autotrade-before-p0-4.dump
    # 2) dry-run（默认）：只输出候选，不写库
    cd /workspace/backend && PYTHONPATH=src python3 scripts/repair/repair_legacy_duplicate_orders.py --dry-run
    # 3) 确认候选后执行
    cd /workspace/backend && PYTHONPATH=src python3 scripts/repair/repair_legacy_duplicate_orders.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from futures_trading.trading.application.legacy_repair import (
    apply_legacy_repair,
    find_legacy_duplicates,
)

from futures_trading.trading.infrastructure.persistence.database import database


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="修复 P0-4 历史重复订单行（只标记/合并，不删除账本）"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="只输出候选，不写库（默认）",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="执行修复（先确保已 pg_dump 备份）",
    )
    parser.add_argument("--account-id", type=int, default=None, help="只处理指定账号")
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="把完整候选/统计写入 JSON 文件（便于留存证据）",
    )
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    apply = bool(args.apply)
    try:
        async with database.session() as session:
            candidates = await find_legacy_duplicates(
                session, account_id=args.account_id
            )
            payload: dict[str, object] = {
                "mode": "apply" if apply else "dry-run",
                "account_id": args.account_id,
                "candidates": [candidate.to_dict() for candidate in candidates],
            }
            if apply:
                stats = await apply_legacy_repair(session, candidates)
                payload["stats"] = stats
            else:
                payload["stats"] = {
                    "link": sum(1 for c in candidates if c.action == "link"),
                    "ambiguous": sum(1 for c in candidates if c.action == "ambiguous"),
                    "skip": sum(1 for c in candidates if c.action == "skip"),
                }
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        print(text)
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(text + "\n", encoding="utf-8")
        return 0
    finally:
        await database.dispose()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
