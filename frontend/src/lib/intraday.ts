/** 分时序列构建（F-72 / S-02）：历史 1m bars 填充 + 订阅后实时 tick 接续。
 *
 * 交易日归属与后端 `today_closes` 同源规则：**交易日 = 有日盘的自然日**；
 * 夜盘（21:00 后）归**下一个交易日**（周五夜盘 → 下周一，跨节假日天然正确）。
 *
 * ❌ 不要只画订阅后的 tick：夜盘 21:00 到页面打开前的左侧会整段空白（F-72）。
 * ❌ 不要把往日 bar 混进当前交易日（任务明确「保持当前/最近交易日」）。
 * ❌ 不要用自然日零点截取（会漏夜盘）；不要用 tick 覆盖同分钟的 bar（重复点）。
 * ❌ 不要用 `ticks[0]` 反推目标交易日：KeepAlive/断线重连后 tickSeries 可能残留
 *    上一交易日的点，会把目标日改写成旧交易日（当前日 bars 全被丢弃）。
 * ✅ tick 先按「交易分钟」聚合（同分钟只留最后一笔），再与 bars 拼接：x 轴是交易
 *    分钟坐标，同分钟多个点只会叠在同一 x 上（hover 多行、价格线回折）。
 */
import type { BarRow } from "../api/market";
import {
  currentTradingDay,
  parseDayStart,
  parseLocalTimestamp,
  tradingDayWindow,
} from "./trading_sessions";

export interface IntradayTick {
  ts: number;
  price: number;
  avg: number | null;
  volume?: number;
}

export interface IntradayPoint {
  ts: number;
  price: number;
  avg: number | null;
  volume?: number;
}

export interface IntradayResult {
  points: IntradayPoint[];
  /** 数据所属交易日 0 点（epoch ms）；x 轴仍按交易分钟定位，不依赖日期。 */
  dayStart: number;
  /** 历史 bars 贡献的点数（E2E 断言左侧是否被填充）。 */
  barsPoints: number;
  /** 实时 tick 贡献的点数。 */
  tickPoints: number;
}

const MINUTE_MS = 60_000;
const DAY_MS = 86_400_000;

/** 分时构建只消费最近窗口：1 个交易日 1m 约 500 根，3000 根覆盖夜盘 + 数日回溯。
 *  store 单 key 可留 20k，但每次 tick 都全量排序/归属计算会拖住主线程（夜盘高频）。 */
export const INTRADAY_BAR_WINDOW = 3000;

/** 只取尾部窗口：不复制未使用的头部，避免 20k × 每 tick 的扫描/排序。 */
function _recentBars(bars: readonly BarRow[] | undefined): readonly BarRow[] {
  if (!bars || bars.length === 0) return [];
  if (bars.length <= INTRADAY_BAR_WINDOW) return bars;
  return bars.slice(bars.length - INTRADAY_BAR_WINDOW);
}

function _midnight(date: Date): number {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
}

function _finiteTs(value: string): number | null {
  return parseLocalTimestamp(value);
}

/** 历史 bars + 实时 tick → 目标交易日分时序列。
 *
 * `dayStart` 是后端 `/api/market/instruments` 返回的目标交易日（`day_start`）：
 * 盘前/休市时后端会回退上一交易日并返回其数据，详情必须用**同一窗口**；
 * 缺失/非法时才用 `now` 推当前交易日。
 * `now` 仅用于判定当前交易日（单测注入）；缺省取系统时间（容器 TZ=Asia/Shanghai）。
 */
export function buildIntraday(params: {
  symbol: string;
  bars1m?: BarRow[];
  bars5m?: BarRow[];
  ticks?: IntradayTick[];
  dayStart?: string | null;
  now?: Date;
}): IntradayResult {
  const now = params.now ?? new Date();
  const backendBase = parseDayStart(params.dayStart);
  const { start, end, base } =
    backendBase !== null
      ? tradingDayWindow(params.symbol, backendBase)
      : currentTradingDay(params.symbol, now);

  // 实时 tick：先按交易分钟聚合（同分钟只留最后一笔价格/均价/累计量），再过滤当前
  // 交易日窗口。tickSeries 在 KeepAlive/断线重连后可能残留上一交易日的点，必须丢弃，
  // 否则会污染目标日（旧日 tick 混进当前分时）。
  const byMinute = new Map<number, IntradayTick>();
  for (const tick of params.ticks ?? []) {
    if (!Number.isFinite(tick.ts) || tick.ts < start || tick.ts > end) continue;
    if (!Number.isFinite(tick.price)) continue;
    byMinute.set(Math.floor(tick.ts / MINUTE_MS), tick);
  }
  // 分钟键数值排序（聚合后最多数百个），避免对原始 tick 全量排序 + Date parse。
  const ticks = [...byMinute.entries()]
    .sort((left, right) => left[0] - right[0])
    .map((entry) => entry[1]);

  // 1m 优先；1m 缺失才回退 5m（两者并存时不可合并——同一时段会重复画点）
  // 输入先切最近窗口：store 可能持有 20k 历史，分时只用尾部。
  const bars1mWindow = _recentBars(params.bars1m);
  const rawBars =
    bars1mWindow.length > 0 ? bars1mWindow : _recentBars(params.bars5m);
  const bars = rawBars
    .map((bar) => ({ ts: _finiteTs(bar.ts), close: Number(bar.close), volume: Number(bar.volume) || 0 }))
    .filter((bar): bar is { ts: number; close: number; volume: number } => bar.ts !== null && Number.isFinite(bar.close))
    .sort((a, b) => a.ts - b.ts);

  if (bars.length === 0) {
    const points = _ticksToPoints(ticks, null, 0, 0).points;
    return { points, dayStart: base, barsPoints: 0, tickPoints: points.length };
  }

  // 目标交易日与 bar 归属：
  //  - 有后端 `day_start` 时它是权威目标交易日（盘前/休市可能已回退上一交易日）。
  //    直接按同一窗口 [start, end] 过滤 bars，与列表 sparkline 完全同源；
  //    ❌ 不要再用「有日盘的自然日」反推——周五夜盘刚开盘时还没有周一日盘 bar，
  //      会被误算到周六，详情就会与列表窗口不一致。
  //  - 无 day_start 时才走旧逻辑：从 bars 推断交易日，并以 base 为准（纯历史回退更早交易日）。
  // ❌ 不要用 ticks[0] 反推 target——旧交易日残留 tick 会把当前日 bars 全部丢掉。
  let target: number;
  let picked: { ts: number; close: number; volume: number }[];
  if (backendBase !== null) {
    target = base;
    picked = bars.filter((bar) => bar.ts >= start && bar.ts <= end);
  } else {
    // 交易日集合 = 有日盘的自然日 ∪ 夜盘归属日（夜盘归下一个交易日）
    const dayDates = [
      ...new Set(
        bars
          .filter((bar) => {
            const hour = new Date(bar.ts).getHours();
            return hour >= 3 && hour < 21;
          })
          .map((bar) => _midnight(new Date(bar.ts))),
      ),
    ].sort((a, b) => a - b);
    /** 夜盘 bar 的自然日 → 所属交易日 0 点（取下一个有日盘的自然日） */
    const nightTd = (date: number): number => dayDates.find((day) => day > date) ?? date + DAY_MS;
    const tdSet = new Set<number>(dayDates);
    for (const bar of bars) {
      const date = new Date(bar.ts);
      if (date.getHours() >= 21) tdSet.add(nightTd(_midnight(date)));
    }
    const tdays = [...tdSet].sort((a, b) => a - b);
    /** bar 时间戳 → 所属交易日 0 点 */
    const tdOf = (ts: number): number | null => {
      const date = new Date(ts);
      const midnight = _midnight(date);
      const hour = date.getHours();
      if (hour >= 21) return nightTd(midnight);
      // 凌晨延续夜盘：交易日就是自然日当天；无日盘数据时也归当日（否则 00:00-02:59 段丢失）
      if (hour < 3) return dayDates.find((day) => day >= midnight) ?? midnight;
      return dayDates.includes(midnight) ? midnight : null;
    };

    if (ticks.length > 0 || tdays.includes(base)) {
      target = base;
    } else {
      const earlier = tdays.filter((day) => day <= base);
      target = earlier.length > 0 ? earlier[earlier.length - 1] : (tdays.find((day) => day > base) ?? base);
    }
    picked = bars.filter((bar) => tdOf(bar.ts) === target);
  }

  // 与 tick 重叠的分钟交给 tick（更细），历史 bars 只填到首个 tick 所在分钟之前
  const firstTickTs = ticks.length > 0 ? ticks[0].ts : Number.POSITIVE_INFINITY;
  const cutoff = Number.isFinite(firstTickTs) ? firstTickTs - (firstTickTs % MINUTE_MS) : Number.POSITIVE_INFINITY;
  const barPoints: IntradayPoint[] = [];
  let cumPV = 0;
  let cumV = 0;
  for (const bar of picked) {
    if (bar.ts >= cutoff) break;
    cumPV += bar.close * bar.volume;
    cumV += bar.volume;
    barPoints.push({
      ts: bar.ts,
      price: bar.close,
      avg: cumV > 0 ? cumPV / cumV : null,
      volume: bar.volume,
    });
  }

  // tick.volume 是**当日累计成交量**：首点用「累计 - 历史 bars 累计」差分，
  // 其余与前一点差分；无历史 bars 时首点为 0（不把全天累计堆到第一分钟）。
  const tickResult = _ticksToPoints(ticks, barPoints.length > 0 ? cumV : null, cumPV, cumV);
  return {
    points: [...barPoints, ...tickResult.points],
    dayStart: target,
    barsPoints: barPoints.length,
    tickPoints: tickResult.points.length,
  };
}

/** tick → 分时点：量为分钟差分，均价优先官方 avg，缺失时延续累计 VWAP。 */
function _ticksToPoints(
  ticks: IntradayTick[],
  prevCumBase: number | null,
  cumPVBase: number,
  cumVBase: number,
): { points: IntradayPoint[] } {
  let prevCum = prevCumBase;
  let cumPV = cumPVBase;
  let cumV = cumVBase;
  const points: IntradayPoint[] = [];
  for (const tick of ticks) {
    const cum = Number.isFinite(tick.volume) ? (tick.volume as number) : 0;
    const volume = prevCum !== null && cum >= prevCum ? cum - prevCum : 0;
    prevCum = cum;
    let avg: number | null = tick.avg;
    if (avg === null || avg === undefined) {
      cumPV += tick.price * volume;
      cumV += volume;
      avg = cumV > 0 ? cumPV / cumV : null;
    }
    points.push({ ts: tick.ts, price: tick.price, avg, volume });
  }
  return { points };
}
