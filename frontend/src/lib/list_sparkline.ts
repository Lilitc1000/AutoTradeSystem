/** 行情列表迷你走势数据：历史 `today_closes/today_ts` + 实时 tickSeries 合并。
 *
 * 列表原先只读 `item.today_closes`（后端 5m 快照，最多 30 秒才更新一次），
 * 盘中看不到最近走势。这里把订阅后的实时 tick 追加到历史末尾：
 *  - 历史 `today_closes/today_ts` 先按**当前交易日窗口**（`currentTradingDay` 的 start/end）
 *    过滤，旧交易日的历史整段丢弃（页面跨日/KeepAlive 后快照可能还是上一交易日的）；
 *  - 有历史序列时，只追加 **晚于最后一根历史** 的 tick（历史已覆盖的分钟不重复画）；
 *  - 没有可用历史时间戳（过滤后无历史，或 today_ts 缺失/与 today_closes 长度不一致）时，
 *    用当前交易日窗口过滤 tickSeries（避免上个交易日的旧点混入）；
 *  - tick 按分钟去重（同一分钟保留最后一个价格），并限制总点数（列表 86 品种 × 多点，
 *    必须限制内存/路径长度）。
 *
 * 纯函数，不依赖 Vue/DOM，单测直接覆盖。
 */

import type { InstrumentItem } from "../api/market";
import { currentTradingDay } from "./trading_sessions";

export interface ListSparklineTick {
  ts: number;
  price: number;
}

export interface ListSparkline {
  values: number[];
  /** 与 values 一一对应的 naive 本地时间字符串（与 today_ts 同格式）。 */
  ts: string[];
  /** 交易日起点（Sparkline 交易分钟 x 轴的启用条件，仅是 truthy 门禁）。 */
  dayStart: number | null;
  /** 是否含实时 tick（供调试/测试断言）。 */
  live: boolean;
}

/** 列表 sparkline 点数上限：足够覆盖最近数小时，又不让 86 张卡片拖慢渲染。 */
export const LIST_SPARKLINE_CAP = 600;

const MINUTE_MS = 60_000;

/** 收盘空窗（20:00–21:00）回看窗口：夜盘品种此时 `currentTradingDay` 已切到下一交易日、
 *  start 落在尚未开盘的 21:00，刚收盘的日盘段仍在 start 之前。12h 大于「日盘收盘 15:00
 *  → 夜盘开盘 21:00」的 6h 空窗，保留当日日盘、丢弃更早交易日。
 *  与 store `_pruneStaleTickSeries` 的判定口径一致（勿只按自然日零点截取）。 */
const STALE_LOOKBACK_MS = 12 * 3600_000;

/** epoch → naive 本地时间（`YYYY-MM-DDTHH:mm:ss`），与后端 today_ts 的解析口径一致。 */
export function localIso(ts: number): string {
  const date = new Date(ts);
  const pad = (value: number) => String(value).padStart(2, "0");
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  );
}

/** 历史 closes/today_ts → 对齐的数值/时间数组；缺失/长度不一致时退化为只有数值。
 *
 * 只保留 **当前交易日窗口（start..end）内** 的点：页面/KeepAlive 跨日后，`instruments`
 * 快照里的 `today_closes/today_ts` 可能还是上一交易日的（列表未刷新或刷新失败），
 * 不过滤会把前一日走势拼到今日 sparkline 左边。
 * `start` 由调用方按「未开盘回看 12h」放宽（20:00–21:00 保留刚收盘的日盘段）。
 * ❌ 不要只按自然日零点截取（有夜盘品种的交易日从前一晚 21:00 开始）。
 */
function _baseSeries(
  item: Pick<InstrumentItem, "today_closes" | "today_ts">,
  day: { start: number; end: number },
): {
  values: number[];
  ts: string[];
  lastTs: number;
} {
  const closes = item.today_closes ?? [];
  const rawTs = item.today_ts ?? [];
  const values: number[] = [];
  const ts: string[] = [];
  for (const [index, close] of closes.entries()) {
    const value = Number(close);
    if (!Number.isFinite(value)) continue;
    const stamp = rawTs[index];
    if (typeof stamp !== "string" || stamp.length === 0) {
      // 时间戳不全：不混用（否则 values/ts 错位，x 轴会整体错乱）。
      return {
        values: closes.filter((v) => Number.isFinite(Number(v))).map(Number),
        ts: [],
        lastTs: Number.NEGATIVE_INFINITY,
      };
    }
    // 无法解析的时间戳同样无法判定所属交易日，按「旧交易日」丢弃。
    const at = Date.parse(stamp);
    if (!Number.isFinite(at) || at < day.start || at > day.end) continue;
    values.push(value);
    ts.push(stamp);
  }
  const lastTs = ts.length > 0 ? Date.parse(ts[ts.length - 1]) : Number.NEGATIVE_INFINITY;
  return {
    values,
    ts,
    lastTs: Number.isFinite(lastTs) ? lastTs : Number.NEGATIVE_INFINITY,
  };
}

/**
 * 合并历史 + 实时 tick → sparkline 序列。
 *
 * @param ticks 订阅起积累的 tickSeries（epoch ms + price）
 * @param now   仅用于「无历史」时判定当前交易日（单测注入）
 */
export function buildListSparkline(params: {
  symbol: string;
  item: Pick<InstrumentItem, "today_closes" | "today_ts" | "closes">;
  ticks?: readonly ListSparklineTick[];
  now?: Date;
}): ListSparkline {
  const { symbol, item, ticks = [] } = params;
  const now = params.now ?? new Date();
  const day = currentTradingDay(symbol, now);
  // 先按当前交易日过滤历史，过滤后为空 = 只有旧交易日数据（已丢弃）。
  // 未到本交易日开盘（20:00–21:00 夜盘切换窗口）时回看 12h，保留刚收盘的日盘段。
  const cutoff = now.getTime() < day.start ? day.start - STALE_LOOKBACK_MS : day.start;
  const today = _baseSeries(item, { start: cutoff, end: day.end });
  const hasToday = today.values.length > 0;
  // 当日历史时间戳必须与数值一一对应，才能用「最后一根历史」作为追加门槛。
  const hasTodayTs = hasToday && today.ts.length === today.values.length;

  // 同一分钟只保留最后一个 tick（tick 频率 1s，直接全画会让路径抖动且点数爆量）。
  // 有对齐的当日历史时间戳时只追加晚于末根的 tick；其余情况（无历史，或历史 values
  // 存在但 ts 缺失/长度不一致，无法定位末根）一律按同一窗口（含未开盘时的 12h 回看）
  // 过滤，避免上一交易日的残留 tick 混入。
  const byMinute = new Map<number, number>();
  for (const tick of ticks) {
    if (!Number.isFinite(tick.ts) || !Number.isFinite(tick.price) || tick.price <= 0) continue;
    if (hasTodayTs) {
      if (tick.ts <= today.lastTs) continue;
    } else if (tick.ts < cutoff || tick.ts > day.end) {
      continue;
    }
    byMinute.set(Math.floor(tick.ts / MINUTE_MS), tick.price);
  }
  const minutes = [...byMinute.keys()].sort((a, b) => a - b);

  // 无当日分时且无实时 tick：保留旧行为——回退日线 closes 预览（均匀分布）。
  if (!hasToday && minutes.length === 0) {
    const daily = (item.closes ?? [])
      .map((value) => Number(value))
      .filter((value) => Number.isFinite(value) && value > 0)
      .slice(-LIST_SPARKLINE_CAP);
    return { values: daily, ts: [], dayStart: null, live: false };
  }

  const values = [...today.values];
  const ts = [...today.ts];
  for (const minute of minutes) {
    values.push(byMinute.get(minute) as number);
    // minute 是「分钟序号」（epoch ms / 60000），必须先还原成 epoch ms 再格式化；
    // ❌ localIso(minute) 会得到 1970-01-01 的时间，Sparkline 交易分钟定位失败后退化
    // 为均匀分布（整条走势占满全宽），夜盘刚开盘时看不出「只走左侧一段」。
    ts.push(localIso(minute * MINUTE_MS));
  }

  // 截断到最近 N 点（保留尾部实时走势）。
  const drop = Math.max(0, values.length - LIST_SPARKLINE_CAP);
  const trimmedValues = drop > 0 ? values.slice(drop) : values;
  const trimmedTs = drop > 0 && ts.length === values.length ? ts.slice(drop) : ts;

  return {
    values: trimmedValues,
    ts: trimmedTs.length === trimmedValues.length ? trimmedTs : [],
    // dayStart 用**当前交易日** 0 点（不是历史首点自然日）：跨日后旧历史被丢弃，
    // 首点只代表夜盘前一自然日，会与今日交易日基准不一致。
    dayStart: day.base,
    live: minutes.length > 0,
  };
}
