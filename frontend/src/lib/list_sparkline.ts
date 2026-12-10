/** 行情列表迷你走势数据：历史 `today_closes/today_ts` + 实时 tickSeries 合并。
 *
 * 与详情分时 `buildIntraday` 使用**同一交易窗口 + 同一 tick 规则**，保证同一品种
 * 列表卡片走势与详情分时价格线一致：
 *  - 历史 `today_closes/today_ts` 先按**目标交易日窗口**过滤，旧交易日的历史整段丢弃
 *    （页面跨日/KeepAlive 后快照可能还是上一交易日的）；窗口优先取后端 `item.day_start`
 *    （盘前/休市时后端已回退上一交易日），缺失/非法才回退 `currentTradingDay`；
 *  - 实时 tick 先按同一窗口过滤（同分钟保留最后一个价格），再与历史合并；
 *  - 有 tick 时历史只保留 **首个 tick 所在分钟之前** 的点，该分钟及之后交给 tick
 *    （tick 更细、历史 bar 让位，避免同一分钟重复画点）——与详情 `buildIntraday`
 *    的 `bar.ts < tickCutoff` 规则一致；
 *  - 无 tick 时保留全部当日历史；
 *  - 合并结果按分钟去重、时间升序，values/ts 严格一一对应；
 *  - 历史时间戳缺失/与数值长度不一致时无法对齐，退化为纯数值序列（ts 清空），
 *    Sparkline 走均匀分布，与既有约定一致。
 *
 * 纯函数，不依赖 Vue/DOM，单测直接覆盖。
 */

import type { InstrumentItem } from "../api/market";
import {
  currentTradingDay,
  parseDayStart,
  parseLocalTimestamp,
  tradingDayWindow,
} from "./trading_sessions";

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

/** 列表 sparkline 点数上限：必须覆盖一个完整交易日（1m 当日序列最多约 555 点，
 *  单日连续分钟窗口上限约 1080），否则详情有全量 1m、列表会截掉左侧导致走势不一致。
 *  1200 留足余量，又不至于让 86 张卡片路径过长。 */
export const LIST_SPARKLINE_CAP = 1200;

const MINUTE_MS = 60_000;

/** 未到本交易日开盘（`now < start`）时的历史回看窗口：21:00 夜盘开盘即已进入本交易日，
 *  正常不会走到这里；12h 大于「日盘收盘 15:00 → 夜盘开盘 21:00」的 6h 空窗，只丢弃更早
 *  交易日、保留当日日盘。作为时段表/开盘口径变化时的兜底。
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
 * `start` 由调用方按「未开盘回看 12h」兜底放宽（20:00–20:59 已属当前交易日，
 * 日盘段天然在窗口内；21:00 夜盘开盘才切新交易日）。
 * ❌ 不要只按自然日零点截取（有夜盘品种的交易日从前一晚 21:00 开始）。
 */
function _baseSeries(
  item: Pick<InstrumentItem, "today_closes" | "today_ts">,
  day: { start: number; end: number },
): { values: number[]; ts: string[]; ats: number[] } {
  const closes = item.today_closes ?? [];
  const rawTs = item.today_ts ?? [];
  const values: number[] = [];
  const ts: string[] = [];
  const ats: number[] = [];
  for (const [index, close] of closes.entries()) {
    const value = Number(close);
    if (!Number.isFinite(value)) continue;
    const stamp = rawTs[index];
    if (typeof stamp !== "string" || stamp.length === 0) {
      // 时间戳不全：不混用（否则 values/ts 错位，x 轴会整体错乱）。
      return {
        values: closes.filter((v) => Number.isFinite(Number(v))).map(Number),
        ts: [],
        ats: [],
      };
    }
    // 无法解析的时间戳同样无法判定所属交易日，按「旧交易日」丢弃。
    // 支持后端空格格式（`YYYY-MM-DD HH:mm:ss`）与 ISO T，避免 Date.parse NaN 丢点。
    const at = parseLocalTimestamp(stamp);
    if (at === null || at < day.start || at > day.end) continue;
    values.push(value);
    ts.push(stamp);
    ats.push(at);
  }
  return { values, ts, ats };
}

/**
 * 合并历史 + 实时 tick → sparkline 序列。
 *
 * @param ticks 订阅起积累的 tickSeries（epoch ms + price）
 * @param now   用于判定当前交易日（单测注入）
 */
export function buildListSparkline(params: {
  symbol: string;
  item: Pick<InstrumentItem, "today_closes" | "today_ts" | "closes" | "day_start">;
  ticks?: readonly ListSparklineTick[];
  now?: Date;
}): ListSparkline {
  const { symbol, item, ticks = [] } = params;
  const now = params.now ?? new Date();
  // 目标交易日优先用后端 `day_start`：盘前/休市时后端会回退上一交易日并返回
  // 其 today series，若这里按 now 推当前交易日，窗口会把序列整段过滤掉（列表丢历史）。
  // 只有 day_start 缺失/非法时才回退 currentTradingDay。
  const backendBase = parseDayStart(item.day_start);
  const day =
    backendBase !== null ? tradingDayWindow(symbol, backendBase) : currentTradingDay(symbol, now);
  // 先按目标交易日窗口过滤历史：20:00–20:59 收盘后仍属当前交易日（21:00 夜盘开盘才切）。
  // 有后端 day_start 时窗口已权威（可能回退上一交易日），直接用 start——与详情完全同源；
  // 只有按 now 推当前交易日且尚未开盘时回看 12h 兜底。
  const cutoff =
    backendBase !== null || now.getTime() >= day.start ? day.start : day.start - STALE_LOOKBACK_MS;
  const today = _baseSeries(item, { start: cutoff, end: day.end });
  const hasToday = today.values.length > 0;
  // 历史时间戳必须与数值一一对应，才能按分钟与 tick 对齐去重。
  const aligned = hasToday && today.ts.length === today.values.length;

  // 1) 先按当前交易日窗口（含未开盘时的 12h 回看）过滤实时 tick，同分钟取最后一笔。
  //    ❌ 不要用自然日零点截取（夜盘品种交易日从前一晚 21:00 开始）。
  const tickByMinute = new Map<number, number>();
  for (const tick of ticks) {
    if (!Number.isFinite(tick.ts) || !Number.isFinite(tick.price) || tick.price <= 0) continue;
    if (tick.ts < cutoff || tick.ts > day.end) continue;
    tickByMinute.set(Math.floor(tick.ts / MINUTE_MS), tick.price);
  }
  const tickMinutes = [...tickByMinute.keys()].sort((a, b) => a - b);

  // 无当日分时且无实时 tick：保留旧行为——回退日线 closes 预览（均匀分布）。
  if (!hasToday && tickMinutes.length === 0) {
    const daily = (item.closes ?? [])
      .map((value) => Number(value))
      .filter((value) => Number.isFinite(value) && value > 0)
      .slice(-LIST_SPARKLINE_CAP);
    return { values: daily, ts: [], dayStart: null, live: false };
  }

  let values: number[];
  let ts: string[];
  if (aligned) {
    // 2) 与详情对齐：历史只画到首个 tick 所在分钟之前，该分钟及之后用 tick。
    const firstTickMinute = tickMinutes.length > 0 ? tickMinutes[0] : Number.POSITIVE_INFINITY;
    // 按分钟键合并（历史先写、tick 覆盖同分钟），最后升序展开：天然去重且一一对应。
    // 时间比较统一换算成「分钟序号」，避免原始 ts 秒级差异导致同分钟漏合并。
    const byMinute = new Map<number, { value: number; ts: string }>();
    for (const [index, value] of today.values.entries()) {
      const minute = Math.floor(today.ats[index] / MINUTE_MS);
      if (minute >= firstTickMinute) continue;
      byMinute.set(minute, { value, ts: today.ts[index] });
    }
    for (const minute of tickMinutes) {
      // minute 是「分钟序号」（epoch ms / 60000），必须先还原成 epoch ms 再格式化；
      // ❌ localIso(minute) 会得到 1970-01-01 的时间，Sparkline 交易分钟定位失败后退化为
      // 均匀分布（整条走势占满全宽），夜盘刚开盘时看不出「只走左侧一段」。
      byMinute.set(minute, {
        value: tickByMinute.get(minute) as number,
        ts: localIso(minute * MINUTE_MS),
      });
    }
    const ordered = [...byMinute.entries()].sort((left, right) => left[0] - right[0]);
    values = ordered.map((entry) => entry[1].value);
    ts = ordered.map((entry) => entry[1].ts);
  } else {
    // 历史时间戳不可对齐：保留全部历史数值 + 窗口内 tick（无法按分钟去重）。
    values = [...today.values];
    for (const minute of tickMinutes) values.push(tickByMinute.get(minute) as number);
    ts = tickMinutes.map((minute) => localIso(minute * MINUTE_MS));
  }

  // 截断到最近 N 点（保留尾部实时走势）。
  const drop = Math.max(0, values.length - LIST_SPARKLINE_CAP);
  const trimmedValues = drop > 0 ? values.slice(drop) : values;
  const trimmedTs = drop > 0 && ts.length === values.length ? ts.slice(drop) : ts;

  return {
    values: trimmedValues,
    ts: trimmedTs.length === trimmedValues.length ? trimmedTs : [],
    // dayStart 用**目标交易日** 0 点（不是历史首点自然日）：跨日后旧历史被丢弃，
    // 首点只代表夜盘前一自然日，会与目标交易日基准不一致。
    dayStart: day.base,
    live: tickMinutes.length > 0,
  };
}
