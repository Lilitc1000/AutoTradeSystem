/** K 线周期选项：标签推导 + 后端 `/api/market/intervals` 响应收窄。
 *
 * 周期列表唯一真相源是后端 `INTERVAL_MINUTES`；内置默认只作为接口失败/未就绪时的
 * 兜底（含 30m，避免后端旧版本漏掉该周期）。展示文案由分钟数推导，后端新增周期
 * 无需同步改前端映射。
 */

import type { MarketInterval } from "../api/market";

/** 接口不可用时的兜底周期（与后端 INTERVAL_MINUTES 当前值一致）。 */
export const DEFAULT_INTERVALS: readonly MarketInterval[] = [
  { key: "1m", minutes: 1 },
  { key: "3m", minutes: 3 },
  { key: "5m", minutes: 5 },
  { key: "15m", minutes: 15 },
  { key: "30m", minutes: 30 },
  { key: "60m", minutes: 60 },
  { key: "4h", minutes: 240 },
  { key: "day", minutes: 1440 },
];

/** 周期按钮文案：日线 / N时 / N分；非法值退回 key。 */
export function intervalLabel(interval: MarketInterval): string {
  const { key, minutes } = interval;
  if (key === "day" || minutes >= 1440) return "日线";
  if (!Number.isFinite(minutes) || minutes <= 0) return key;
  if (minutes % 60 === 0) return `${minutes / 60}时`;
  return `${minutes}分`;
}

/** 收窄接口原始响应：只接受 `{key, minutes}` 均合法的条目，未知结构丢弃。 */
export function normalizeIntervals(value: unknown): MarketInterval[] {
  if (!Array.isArray(value)) return [];
  const result: MarketInterval[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const { key, minutes } = item as { key?: unknown; minutes?: unknown };
    const parsed = Number(minutes);
    if (typeof key !== "string" || key.length === 0) continue;
    if (!Number.isFinite(parsed) || parsed <= 0) continue;
    result.push({ key, minutes: parsed });
  }
  return result;
}
