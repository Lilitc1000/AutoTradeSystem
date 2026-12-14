/** 回测页局部展示纯函数（从 BacktestView 抽出，输出保持不变）。
 *
 *  `fmtNum/metricClass` 目前是本页专属口径（与 `lib/format` 的收敛另行评估），
 *  只抽不改：锁定旧输出，后续收敛时再评估等价性。
 */

import type { BacktestRunSummary } from "../../../api/backtest";
import { localReceiveTime } from "../../../lib/time_display";

/** 策略展示名：优先后端名称，历史内置任务回退中文名。 */
export function strategyLabel(item: BacktestRunSummary | null): string {
  if (!item) return "-";
  if (item.strategy_name) return item.strategy_name;
  if (item.strategy_id && item.strategy_id !== "TREND_ATR") return item.strategy_id;
  return "内置趋势策略";
}

/** 完整日期时间（`YYYY-MM-DD HH:mm:ss`），缺失显示 `-`。 */
export function fmtTime(value: string | null | undefined): string {
  return value ? localReceiveTime(value, { seconds: true }) : "-";
}

export function fmtNum(value: string | number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || value === "") return "-";
  const n = Number(value);
  return Number.isFinite(n)
    ? n.toLocaleString("zh-CN", { maximumFractionDigits: digits })
    : String(value);
}

export function metricClass(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "";
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "";
  return n > 0 ? "text-up" : "text-down";
}

export function offsetLabel(offset: string): string {
  if (offset === "OPEN") return "开仓";
  if (offset === "CLOSE") return "平仓";
  if (offset === "CLOSE_TODAY") return "平今";
  if (offset === "CLOSE_YESTERDAY") return "平昨";
  return offset;
}

export function sideLabel(direction: string): string {
  return direction === "LONG" ? "多" : direction === "SHORT" ? "空" : direction;
}

export type StatusTagType = "default" | "success" | "warning" | "error" | "info";

export function statusType(status: string): StatusTagType {
  if (status === "SUCCEEDED") return "success";
  if (status === "RUNNING" || status === "PENDING") return "warning";
  if (status === "FAILED") return "error";
  return "default";
}

export function isRunning(item: BacktestRunSummary | null): boolean {
  return item !== null && ["PENDING", "RUNNING"].includes(item.status);
}

/** 详情 K 线周期选项（原 BacktestView 常量，定位时间线/图表下拉共用）。 */
export const CHART_INTERVAL_OPTIONS = [
  { label: "日线", value: "day" },
  { label: "4h", value: "4h" },
  { label: "60m", value: "60m" },
  { label: "30m", value: "30m" },
  { label: "15m", value: "15m" },
  { label: "5m", value: "5m" },
  { label: "3m", value: "3m" },
  { label: "1m", value: "1m" },
];
