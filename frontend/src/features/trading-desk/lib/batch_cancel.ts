/** 挂单批量撤单展示纯函数：范围/结果 → 用户可读中文。
 *
 *  202 仅代表撤单请求已入队，不代表订单已撤销；文案必须说“已提交/等待柜台确认”，
 *  不得把 accepted 说成“已撤销”。skipped 原因由后端给出中文，缺失时给通用兜底。
 */
import type { TradeGuardBatchCancelResult } from "../../../api/trade_guard";
import type { Order } from "../../../api/types";
import { fmt } from "../../../lib/format";
import { orderDirectionLabel, orderOffsetLabel } from "../../../lib/status_text";

export type BatchCancelKind = "selected" | "all" | "all-filtered";

export function batchConfirmTitle(kind: BatchCancelKind): string {
  return kind === "selected" ? "确认撤销所选挂单" : "确认撤销全部挂单";
}

/** 单笔挂单摘要（合约 / 方向开平 / 数量 / 价格），用于二次确认明细。 */
export function batchOrderLine(order: Order): string {
  const price = order.price_type === "LIMIT" ? fmt(order.limit_price) : order.price_type === "MARKET" ? "市价" : order.price_type;
  return `${order.contract} ${orderDirectionLabel(order.direction)}${orderOffsetLabel(order.offset)} ${fmt(order.quantity, 0)} 手 · ${price}`;
}

/** 批量撤单结果通知：accepted 仅表示已提交，skipped 展示原因。 */
export function batchCancelNotice(result: TradeGuardBatchCancelResult): { type: "success" | "warning"; text: string } {
  const accepted = Array.isArray(result.accepted) ? result.accepted : [];
  const skipped = Array.isArray(result.skipped) ? result.skipped : [];
  const acceptedCount = accepted.length;
  const skippedCount = skipped.length;
  if (acceptedCount > 0 && skippedCount === 0) {
    return { type: "success", text: `撤单已提交：${acceptedCount} 笔，等待柜台确认；正在刷新挂单状态` };
  }
  if (acceptedCount > 0) {
    const reason = skipped[0]?.reason?.trim() || "当前不可撤销";
    return { type: "warning", text: `撤单已提交 ${acceptedCount} 笔，${skippedCount} 笔未提交（${reason}）；请刷新后核对挂单` };
  }
  if (skippedCount > 0) {
    const reason = skipped[0]?.reason?.trim() || "当前不可撤销";
    return { type: "warning", text: `没有可撤挂单：${skippedCount} 笔未提交（${reason}）；已刷新当前挂单` };
  }
  return { type: "warning", text: "没有可撤销的挂单；已刷新当前挂单" };
}
