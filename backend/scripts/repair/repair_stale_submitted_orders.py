"""B7 遗留活动订单修复脚本：按柜台订单快照把已撤单标记为 CANCELLED。

背景（retest4，2026-11-04）：
- SimNow 7x24 外部撤单后柜台 ``OrderStatus=5 & OrderSubmitStatus=3``，
  旧映射仍落本地 SUBMITTED；重启补拉/周期对账因映射同源而漏报。
- 本地已有 7 笔 SUBMITTED，柜台均已撤（证据见
  ``backend/data/acceptance/ctp-sync/20261104/retest4/preflight/``）。

修复原则：
1. **只读诊断**：默认 dry-run，只打印本地活动订单、柜台快照三件套与候选；
2. **幂等修复**：apply 只把三件套精确匹配、柜台明确 5/3 的本地活动订单
   置 CANCELLED；不删除任何 orders/trades/audit_log 行；
3. 每笔实际变更追加 audit_log（action=order.cancelled_from_broker_snapshot）；
4. 重复执行第二次为 0 候选。

柜台快照来源（二选一）：
- ``--ctp --account-id N``：脚本直连 CTP 查询（**必须先停 trade_gateway**，
  避免同账号双会话；仅 SimNow）；
- ``--broker-orders-json FILE``：读取已导出的委托快照（list 或 {"orders": [...]}）。

用法（app 容器内，仓库根 /workspace）：
    # 1) dry-run（默认）
    cd /workspace/backend && PYTHONPATH=src python3 \
      scripts/repair/repair_stale_submitted_orders.py --account-id 318 \
      --broker-orders-json /tmp/broker-orders.json

    # 2) 确认候选后执行（执行前按验收规范备份 DB）
    cd /workspace/backend && PYTHONPATH=src python3 \
      scripts/repair/repair_stale_submitted_orders.py --account-id 318 \
      --broker-orders-json /tmp/broker-orders.json --apply --confirm-apply
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from futures_trading.common.crypto import decrypt
from futures_trading.trading.application.broker_sync import (
    apply_cancelled_orders_from_snapshot,
    cancelled_snapshot_keys,
)
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import Order, TradeAccount

_ACTIVE = frozenset({"PENDING", "SUBMITTED", "PARTIAL"})
_LEGACY_DUPLICATE_REASON = "legacy_duplicate"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="B7 遗留活动订单修复：按柜台快照把已撤单标记 CANCELLED（不删账本）"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只诊断，不写库（默认）")
    mode.add_argument("--apply", action="store_true", help="执行修复（需 --confirm-apply）")
    parser.add_argument("--confirm-apply", action="store_true", help="apply 二次确认")
    parser.add_argument("--account-id", type=int, default=None, help="账号 ID（默认全部账号）")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--ctp", action="store_true", help="直连 CTP 查询委托快照（先停 trade_gateway）")
    source.add_argument("--broker-orders-json", type=Path, default=None, help="柜台委托快照 JSON")
    parser.add_argument("--actor", default="backend-repair-script")
    parser.add_argument("--json-out", type=Path, default=None)
    return parser.parse_args(argv)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _load_snapshot_file(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return {"orders": payload}
    if isinstance(payload, dict):
        return {"orders": list(payload.get("orders") or [])}
    raise ValueError("快照 JSON 必须是数组或 {'orders': [...]}")


def _account_facts(order: Order) -> dict[str, Any]:
    return {
        "order_id": order.order_id,
        "account_id": order.account_id,
        "contract": order.contract,
        "direction": order.direction,
        "offset": order.offset,
        "quantity": str(order.quantity),
        "filled_quantity": str(order.filled_quantity),
        "status": order.status,
        "order_ref": order.order_ref,
        "front_id": order.front_id,
        "session_id": order.session_id,
        "created_at": _iso(order.created_at),
        "updated_at": _iso(order.updated_at),
    }


async def _query_ctp_snapshot(account_id: int) -> dict[str, Any]:
    """直连 CTP 查询委托/成交/持仓快照（只读；先停 trade_gateway）。"""
    from futures_trading.trading.infrastructure.ctp.adapters import (  # noqa: PLC0415
        CtpConfig,
        CtpTradeGateway,
    )
    from futures_trading.trading.infrastructure.messaging.bus import MessageBus  # noqa: PLC0415

    async with database.session() as session:
        account = await session.get(TradeAccount, account_id)
        if account is None:
            raise KeyError(f"交易账号不存在: {account_id}")
        config = CtpConfig(
            broker_id=account.broker_id,
            user_id=account.user_id,
            password=decrypt(account.encrypted_password),
            app_id=account.app_id,
            auth_code=decrypt(account.encrypted_auth_code) if account.encrypted_auth_code else "",
            md_front=account.md_front,
            trade_front=account.trade_front,
            flow_dir=f"/tmp/futures_ctp/repair-{account_id}",
        )
    bus = MessageBus()
    gateway = CtpTradeGateway(config, bus)
    try:
        await gateway.start()
        return await gateway.reconciliation_snapshot()
    finally:
        with contextlib.suppress(Exception):
            await gateway.stop()
        with contextlib.suppress(Exception):
            await bus.close()


async def _load_snapshot(args: argparse.Namespace, account_id: int) -> dict[str, Any]:
    if args.broker_orders_json is not None:
        return _load_snapshot_file(args.broker_orders_json)
    if args.ctp:
        return await _query_ctp_snapshot(account_id)
    raise ValueError("必须提供 --ctp 或 --broker-orders-json")


async def _run(args: argparse.Namespace) -> int:
    if args.apply and not args.confirm_apply:
        print("apply 需要同时传 --confirm-apply（先跑 dry-run 核对候选）", file=sys.stderr)
        return 2
    if args.broker_orders_json is not None and args.account_id is None:
        print(
            "使用 --broker-orders-json 时必须指定 --account-id，避免三件套跨账号误匹配",
            file=sys.stderr,
        )
        return 2
    payload: dict[str, Any] = {
        "mode": "apply" if args.apply else "dry-run",
        "account_id": args.account_id,
        "snapshot_source": (
            str(args.broker_orders_json) if args.broker_orders_json else "ctp" if args.ctp else None
        ),
        "accounts": [],
        "applied": [],
    }
    code = 0
    try:
        async with database.session() as session:
            if args.account_id is not None:
                account_ids = [args.account_id]
            else:
                account_ids = list(
                    (await session.execute(select(TradeAccount.id))).scalars().all()
                )
        for account_id in account_ids:
            snapshot = await _load_snapshot(args, int(account_id))
            keys = cancelled_snapshot_keys(snapshot)
            async with database.session() as session:
                rows = list(
                    (
                        await session.execute(
                            select(Order).where(
                                Order.account_id == account_id,
                                Order.status.in_(tuple(_ACTIVE)),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            local_active = [
                row
                for row in rows
                if row.reject_reason != _LEGACY_DUPLICATE_REASON
            ]
            candidates = [
                row
                for row in local_active
                if (
                    int(row.front_id or 0),
                    int(row.session_id or 0),
                    str(row.order_ref or ""),
                )
                in keys
            ]
            unmatched = [
                row
                for row in local_active
                if row not in candidates
            ]
            account_payload: dict[str, Any] = {
                "account_id": account_id,
                "broker_cancelled_keys": [
                    {"front_id": f, "session_id": s, "order_ref": r}
                    for f, s, r in sorted(keys)
                ],
                "local_active_count": len(local_active),
                "candidates": [_account_facts(row) for row in candidates],
                "unmatched_active": [_account_facts(row) for row in unmatched],
            }
            if args.apply and candidates:
                async with database.session() as session:
                    changed = await apply_cancelled_orders_from_snapshot(
                        session,
                        snapshot,
                        account_id=account_id,
                        actor=args.actor,
                    )
                account_payload["changed"] = changed
                payload["applied"].extend(changed)
            elif args.apply:
                account_payload["changed"] = []
            payload["accounts"].append(account_payload)
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        print(text)
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(text + "\n", encoding="utf-8")
        return code
    finally:
        await database.dispose()


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(_run(_parse_args(argv)))
    except (ValueError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
