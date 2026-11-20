/** 分时图 tooltip 参数去重（ECharts axis trigger）。
 *
 * store 的 `tickSeries` 现已按交易分钟 upsert（同分钟只留最后一个点），正常情况下
 * 同 x 不会有多点；这里仍做防御性去重：历史点/多系列/外部传入数据仍可能在同一个
 * 交易分钟坐标上出现多个参数，ECharts axis tooltip 会把它们全部塞进 formatter，
 * 表现为悬浮出现多行「价格/均价」。
 *
 * 归并规则：按 seriesName 分组，每个 series 只保留与当前 axis x 最近的一个；
 * 距离相同（通常是同 x）保留后出现的那个。Map 首次插入顺序即 series 声明顺序。
 *
 * 纯函数、无 ECharts 依赖，便于单测。
 */

export interface TooltipSeriesPoint {
  name: string;
  value: [number, number];
}

function _toPoint(param: unknown): TooltipSeriesPoint | null {
  if (!param || typeof param !== "object") return null;
  const { seriesName, value } = param as { seriesName?: unknown; value?: unknown };
  if (typeof seriesName !== "string" || seriesName.length === 0) return null;
  if (!Array.isArray(value)) return null;
  const [x, y] = value;
  if (typeof x !== "number" || typeof y !== "number") return null;
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
  return { name: seriesName, value: [x, y] };
}

/** 去重并按 series 首次出现顺序返回；axisX 为 null 时等距，保留最后一个。 */
export function dedupeTooltipSeries(params: unknown, axisX: number | null): TooltipSeriesPoint[] {
  const list = Array.isArray(params) ? params : params == null ? [] : [params];
  const hasAxis = axisX !== null && Number.isFinite(axisX);
  const picked = new Map<string, { point: TooltipSeriesPoint; distance: number }>();
  for (const raw of list) {
    const point = _toPoint(raw);
    if (!point) continue;
    const distance = hasAxis ? Math.abs(point.value[0] - (axisX as number)) : 0;
    const prev = picked.get(point.name);
    if (!prev || distance <= prev.distance) picked.set(point.name, { point, distance });
  }
  return [...picked.values()].map((entry) => entry.point);
}
