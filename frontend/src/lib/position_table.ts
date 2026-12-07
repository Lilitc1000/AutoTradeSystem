/** 持仓表展示口径（F-10 §8.2）：只保留 4 个数据列；总览不提供平仓操作。
 *
 *  平仓只在品种详情页 OrderPanel 完成；总览点击持仓行跳转详情。
 *  浮盈浮亏只读后端 `float_pnl`（柜台 PositionProfit 或后端 DERIVED），
 *  前端不得用本地行情/均价推算；字段缺失显示 `--`，不得显示 0。
 */

import type { Position } from "../api/types";
import { changeClass, fmt } from "./format";

export const POSITION_COLUMN_TITLES = ["合约", "方向", "持仓数量", "浮盈浮亏"] as const;

export function positionPnlText(row: Pick<Position, "float_pnl">): string {
  return fmt(row.float_pnl);
}

export function positionPnlClass(row: Pick<Position, "float_pnl">): string {
  if (row.float_pnl === null || row.float_pnl === undefined || row.float_pnl === "") {
    return "text-flat";
  }
  const value = Number(row.float_pnl);
  if (!Number.isFinite(value)) return "text-flat";
  return changeClass(value);
}
