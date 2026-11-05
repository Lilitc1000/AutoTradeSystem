"""B6 误关联修复脚本：把柜台快照错误回填到历史订单的三件套解除（不删账本）。

背景（retest3，2026-11-04）：
- 停机期间外部探针下 hc2701 单（OrderRef=794360016），首次订单快照缺
  FrontID/SessionID；
- 旧 broker_sync 按 contract/direction/offset/quantity 唯一业务键，把三件套
  回填到 11-02 已 FILLED 的历史 manual 订单 444；
- 该柜台订单在本地没有独立行，对账持续报
  ``order_diffs=["柜台活动委托本地不存在 ... OrderRef=794360016"]``。

修复原则（不删除任何 orders/trades/audit_log 行）：
1. 诊断：打印目标订单、成交、同三件套/同业务键候选，判断是否符合误关联特征；
2. dry-run（默认）：只输出事实与建议，不写库；
3. apply：仅在显式确认目标订单/OrderRef/FrontID/SessionID 且目标为终态、
   没有柜台成交号、无其他行占用同一三件套时，清空目标行的
   order_ref/front_id/session_id，并追加 audit_log；
4. 清理后由 trade_gateway 下一次重启同步/周期对账按柜台快照重建
   ``ctp:{front}:{session}:{ref}`` 外部订单行（脚本不伪造柜台成交）。

用法（app 容器内）：
    cd /workspace/backend && PYTHONPATH=src python3 \
      scripts/repair/repair_mislinked_broker_order.py \
      --order-id manual-e0cd791ef3feecc4374c1a62

    # 确认 dry-run 输出后执行（示例；执行前先按验收规范备份 DEV 库）：
    cd /workspace/backend && PYTHONPATH=src python3 \
      scripts/repair/repair_mislinked_broker_order.py \
      --order-id manual-e0cd791ef3feecc4374c1a62 --apply \
      --confirm-order-id manual-e0cd791ef3feecc4374c1a62 \
      --expect-order-ref 794360016 --expect-front-id 1 \
      --expect-session-id 557270514
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import AuditLog, Order, Trade

_ACTIVE = frozenset({"PENDING", "SUBMITTED", "PARTIAL"})
_TERMINAL = frozenset({"FILLED", "CANCELLED", "REJECTED"})


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="B6 误关联修复：解除历史订单被错误回填的柜台三件套（不删账本）"
    )
    parser.add_argument("--order-id", required=True, help="被误关联的本地 order_id")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只诊断，不写库（默认）")
    mode.add_argument("--apply", action="store_true", help="执行解除（需显式确认参数）")
    parser.add_argument("--confirm-order-id", default=None, help="apply 时必须等于 --order-id")
    parser.add_argument("--expect-order-ref", default=None, help="apply 时校验当前 OrderRef")
    parser.add_argument("--expect-front-id", type=int, default=None)
    parser.add_argument("--expect-session-id", type=int, default=None)
    parser.add_argument("--actor", default="backend-repair-script")
    parser.add_argument("--json-out", type=Path, default=None)
    return parser.parse_args(argv)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _order_facts(order: Order, trades: list[Trade]) -> dict[str, Any]:
    return {
        "order_id": order.order_id,
        "account_id": order.account_id,
        "contract": order.contract,
        "direction": order.direction,
        "offset": order.offset,
        "quantity": str(order.quantity),
        "status": order.status,
        "filled_quantity": str(order.filled_quantity),
        "order_ref": order.order_ref,
        "front_id": order.front_id,
        "session_id": order.session_id,
        "reject_reason": order.reject_reason,
        "created_at": _iso(order.created_at),
        "updated_at": _iso(order.updated_at),
        "trades": [
            {
                "id": trade.id,
                "trade_id": trade.trade_id,
                "trade_date": trade.trade_date,
                "quantity": str(trade.quantity),
                "price": str(trade.price),
                "ts": _iso(trade.ts),
            }
            for trade in trades
        ],
    }


async def _diagnose(session: Any, order_id: str) -> tuple[dict[str, Any], list[str]]:
    order = (
        await session.execute(select(Order).where(Order.order_id == order_id))
    ).scalar_one_or_none()
    if order is None:
        return {"order_id": order_id, "found": False}, ["订单不存在，无法诊断"]

    trades = (
        (
            await session.execute(
                select(Trade).where(Trade.order_pk == order.id).order_by(Trade.ts)
            )
        )
        .scalars()
        .all()
    )
    facts = _order_facts(order, list(trades))
    notes: list[str] = []

    # 同一三件套是否被其他本地订单占用
    triple_rows: list[Order] = []
    if order.order_ref and order.front_id is not None and order.session_id is not None:
        triple_rows = list(
            (
                await session.execute(
                    select(Order).where(
                        Order.order_ref == order.order_ref,
                        Order.front_id == order.front_id,
                        Order.session_id == order.session_id,
                        Order.id != order.id,
                    )
                )
            )
            .scalars()
            .all()
        )
    facts["same_triple_orders"] = [
        {
            "order_id": row.order_id,
            "status": row.status,
            "created_at": _iso(row.created_at),
        }
        for row in triple_rows
    ]

    # 同业务键、无 OrderRef 的其他历史订单（潜在的误关联候选背景）
    business_rows = list(
        (
            await session.execute(
                select(Order).where(
                    Order.contract == order.contract,
                    Order.direction == order.direction,
                    Order.offset == order.offset,
                    Order.quantity == order.quantity,
                    Order.id != order.id,
                )
            )
        )
        .scalars()
        .all()
    )
    facts["same_business_key_orders"] = [
        {
            "order_id": row.order_id,
            "status": row.status,
            "order_ref": row.order_ref,
            "created_at": _iso(row.created_at),
        }
        for row in business_rows
    ]

    if not order.order_ref and order.front_id is None and order.session_id is None:
        notes.append("目标订单没有三件套，无需解除")
    if order.status not in _TERMINAL and order.status not in _ACTIVE:
        notes.append(f"未知状态 {order.status!r}，请人工核对")
    if order.status in _TERMINAL and order.order_ref:
        notes.append(
            "目标为终态但带柜台三件套：若成交 ts 早于三件套对应柜台订单，"
            "高度疑似历史行被新外部快照回填"
        )
    if any(str(trade.trade_id or "").strip() for trade in trades):
        notes.append(
            "目标订单存在柜台成交号（trade_id 非空）：不能仅凭时间判断误关联，"
            "apply 将拒绝，需人工核对"
        )
    else:
        notes.append(
            "目标订单成交均无柜台成交号（trade_id 为空）：符合“历史手工成交被"
            "新外部订单占用三件套”的特征"
        )
    if triple_rows:
        notes.append(
            f"同一三件套仍被其他 {len(triple_rows)} 行占用：apply 将拒绝，"
            "避免解除后映射到错误行"
        )
    if not any(row.order_id.startswith("ctp:") for row in business_rows):
        notes.append(
            "同业务键没有外部 ctp:* 行：解除后等待 trade_gateway 重启同步/对账"
            "按柜台快照重建外部订单行"
        )
    proposed: list[str] = []
    if (
        order.order_ref
        and order.status in _TERMINAL
        and not triple_rows
        and not any(str(trade.trade_id or "").strip() for trade in trades)
    ):
        proposed = [
            "解除误关联：UPDATE orders SET order_ref=NULL, front_id=NULL, "
            "session_id=NULL（只清三件套，不删除行、不改成交/状态）",
            "追加 audit_log：action=order.unlink_mislinked_broker_snapshot",
            "重启 trade_gateway 触发 ReqQryOrder，按完整三件套重建 "
            f"ctp:{order.front_id}:{order.session_id}:{order.order_ref} 外部订单行",
            "复查 /api/trading/reconciliation 的 order_diffs 为空",
        ]
    facts["proposed_actions"] = proposed
    return {"found": True, "order": facts, "notes": notes}, notes


def _validate_apply(
    args: argparse.Namespace, payload: dict[str, Any]
) -> list[str]:
    errors: list[str] = []
    if not args.apply:
        return errors
    if not args.confirm_order_id or args.confirm_order_id != args.order_id:
        errors.append("apply 必须显式传入 --confirm-order-id 且等于 --order-id")
    order = payload.get("order") or {}
    if not order:
        errors.append("目标订单不存在")
        return errors
    if order.get("status") not in _TERMINAL:
        errors.append("目标订单不是终态，拒绝解除（避免影响活动订单对账）")
    if args.expect_order_ref is not None and order.get("order_ref") != args.expect_order_ref:
        errors.append("当前 OrderRef 与 --expect-order-ref 不一致")
    if args.expect_front_id is not None and order.get("front_id") != args.expect_front_id:
        errors.append("当前 FrontID 与 --expect-front-id 不一致")
    if args.expect_session_id is not None and order.get("session_id") != args.expect_session_id:
        errors.append("当前 SessionID 与 --expect-session-id 不一致")
    if order.get("same_triple_orders"):
        errors.append("同一三件套仍被其他行占用，拒绝解除")
    if any(
        str(trade.get("trade_id") or "").strip()
        for trade in order.get("trades") or []
    ):
        errors.append("目标订单含柜台成交号，拒绝自动解除，需人工核对")
    return errors


async def _run(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"mode": "apply" if args.apply else "dry-run", "order_id": args.order_id}
    code = 0
    try:
        async with database.session() as session:
            diagnosis, _notes = await _diagnose(session, args.order_id)
            payload.update(diagnosis)
            errors = _validate_apply(args, diagnosis)
            payload["validation_errors"] = errors
            if args.apply:
                if errors:
                    payload["applied"] = False
                    code = 2
                else:
                    order = (
                        await session.execute(
                            select(Order)
                            .where(Order.order_id == args.order_id)
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one()
                    before = {
                        "order_ref": order.order_ref,
                        "front_id": order.front_id,
                        "session_id": order.session_id,
                    }
                    # 只解除三件套，不删除、不改成交；历史订单恢复为纯本地行。
                    order.order_ref = None
                    order.front_id = None
                    order.session_id = None
                    order.updated_at = datetime.now(UTC)
                    session.add(
                        AuditLog(
                            action="order.unlink_mislinked_broker_snapshot",
                            actor=args.actor,
                            detail={
                                "order_id": args.order_id,
                                "before": before,
                                "reason": "B6 broker snapshot business-key mislink",
                            },
                        )
                    )
                    payload["applied"] = True
                    payload["after"] = {
                        "order_ref": order.order_ref,
                        "front_id": order.front_id,
                        "session_id": order.session_id,
                    }
                    payload["next_steps"] = [
                        "重启/等待 trade_gateway 重启同步（ReqQryOrder）",
                        "确认生成本地外部订单行 ctp:{front}:{session}:{ref}",
                        "复查 GET /api/trading/reconciliation 的 order_diffs 为空",
                    ]
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        print(text)
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(text + "\n", encoding="utf-8")
        return code
    finally:
        await database.dispose()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
