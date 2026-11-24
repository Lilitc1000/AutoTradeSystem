/** 期货品种交易时段表（分时图固定 x 轴 + 交易日计算）。

规则依据（交易所官方交易时间）：
- **夜盘属于下一个交易日**：周五 21:00 的夜盘算「下周一」交易日，与日盘合并。
  故有夜盘品种的交易日 = 前一交易日晚 21:00 → 当日日盘收盘（跨周末/节假日时
  夜盘在数个自然日前，**坐标换算不得依赖"前一自然日"假设**）。
  **切换点是 21:00 夜盘开盘**（主流期货软件口径）：20:00–20:59 日盘收盘后仍属当前交易日。
- 夜盘收盘三档：
  * 21:00-23:00：多数黑色/化工/农产品
  * 21:00-次日 01:00：有色金属（cu al zn pb ni sn ss ao bc ad）
  * 21:00-次日 02:30：贵金属与原油（au ag sc）
- 无夜盘：中金所全部、大商所 jd/fb/bb/lh/lg、郑商所 UR/PK/CJ、wr、ec。
  （CY 棉纱、rr 粳米有夜盘，勿再误列入无夜盘表——F-113）
- 日盘：商品 09:00-10:15 / 10:30-11:30 / 13:30-15:00；
  中金所股指 IF/IC/IH/IM 09:30-11:30 / 13:00-15:00；
  中金所国债 T/TF/TS/TL 09:30-11:30 / 13:00-15:15（收盘晚 15 分钟——F-113）。

**坐标模型**（重要，勿改回"相对交易日 0 点的分钟数"——那会把跨零点夜盘的
时长算错、且周五夜盘→周一的映射失效）：
- 夜盘段以**前一自然日 0 点**为时钟基准：21:00 = 1260，23:00 = 1380，
  次日 01:00 = 1500，次日 02:30 = 1590；
- 日盘段以**交易日 0 点**为时钟基准：09:00 = 540 … 15:00 = 900；
- bar → 交易分钟：夜盘 bar（21:00 后）pos = clock - 1260；跨零点延续（00:00-02:59）
  pos = clock + 1440 - 1260；日盘 bar pos = clock - 段起点。
*/

export interface TimeSpan {
  startClock: number; // 夜盘段：前一自然日 0 点基准（21:00 = 1260）；日盘段：交易日 0 点基准
  endClock: number; // 夜盘跨零点用 >1440（01:00 = 1500、02:30 = 1590）
  night: boolean;
}

/** 夜盘到次日 01:00（有色金属）。 */
const NIGHT_0100 = new Set(["cu", "al", "zn", "pb", "ni", "sn", "ss", "ao", "bc", "ad"]);
/** 夜盘到次日 02:30（贵金属 + 原油）。 */
const NIGHT_0230 = new Set(["au", "ag", "sc"]);
/** 无夜盘品种。 */
const NO_NIGHT = new Set([
  "IF", "IC", "IH", "IM", "T", "TF", "TS", "TL", // 中金所
  "wr", "ec", // 线材、集运指数（欧线）
  "jd", "fb", "bb", "lh", "lg", // 大商所无夜盘：鸡蛋/胶合板/刨花板/生猪/原木
  "UR", "PK", "CJ", // 郑商所无夜盘：尿素/花生/红枣
]);
/** 中金所股指：09:30-11:30 / 13:00-15:00。 */
const CFFEX_EQUITY = new Set(["IF", "IC", "IH", "IM"]);
/** 中金所国债：09:30-11:30 / 13:00-15:15（收盘比股指晚 15 分钟）。 */
const CFFEX_BOND = new Set(["T", "TF", "TS", "TL"]);

/** 运行时夜盘覆盖（后端按分钟数据推断的 has_night——比静态表可靠，
 * 新品种/无夜盘品种自动正确）。tradingSpans 优先查这里。 */
const nightOverride = new Map<string, boolean>();

export function setNightOverride(symbol: string, hasNight: boolean): void {
  nightOverride.set(symbol, hasNight);
}

export function isNightSymbol(symbol: string): boolean {
  return nightOverride.get(symbol) ?? !NO_NIGHT.has(symbol);
}

/** 品种交易日内的时段序列：夜盘在前，日盘在后。 */
export function tradingSpans(symbol: string): TimeSpan[] {
  const cffex = CFFEX_EQUITY.has(symbol) || CFFEX_BOND.has(symbol);
  const day: TimeSpan[] = (cffex
    ? [
        { startClock: 570, endClock: 690, night: false },
        // 国债 15:15 收盘；股指 15:00（F-113）
        { startClock: 780, endClock: CFFEX_BOND.has(symbol) ? 915 : 900, night: false },
      ]
    : [
        { startClock: 540, endClock: 615, night: false },
        { startClock: 630, endClock: 690, night: false },
        { startClock: 810, endClock: 900, night: false },
      ]);
  if (!isNightSymbol(symbol)) return day;
  const endClock = NIGHT_0230.has(symbol) ? 1590 : NIGHT_0100.has(symbol) ? 1500 : 1380;
  return [{ startClock: 1260, endClock, night: true }, ...day];
}

/** 交易日内的"交易分钟"坐标布局：各时段首尾相接，跳过休盘（不留缺口）。 */
export interface SessionLayout {
  total: number; // 交易日总交易分钟数
  spans: { fromIdx: number; toIdx: number; startClock: number; label: string; night: boolean }[];
  ticks: { idx: number; label: string }[]; // 刻度：各时段**起点** + 最终收盘（简洁）
}

export function sessionLayout(symbol: string): SessionLayout {
  const spans: SessionLayout["spans"] = [];
  const ticks: SessionLayout["ticks"] = [];
  let acc = 0;
  const list = tradingSpans(symbol);
  list.forEach((s, i) => {
    const dur = s.endClock - s.startClock;
    const label = fmtClock(s.night ? s.startClock % 1440 : s.startClock);
    spans.push({ fromIdx: acc, toIdx: acc + dur, startClock: s.startClock, label, night: s.night });
    ticks.push({ idx: acc, label }); // 只标时段起点
    acc += dur;
    if (i === list.length - 1) ticks.push({ idx: acc, label: fmtClock(s.endClock % 1440) });
  });
  return { total: acc, spans, ticks };
}

/** 时间戳 → 交易分钟坐标（按 bar 自身时钟归属时段；休盘被压缩，
 * 跨零点夜盘与"周五夜盘归下周一"的跨天场景都天然正确——不依赖任何基准日）。
 */
export function toTradingMinute(symbol: string, ts: number): number | null {
  const d = new Date(ts);
  const clock = d.getHours() * 60 + d.getMinutes();
  const night = d.getHours() >= 21;
  const early = d.getHours() < 3; // 跨零点夜盘延续（00:00-02:59）
  let acc = 0;
  for (const s of tradingSpans(symbol)) {
    if (s.night) {
      // 夜盘段：晚间 bar clock-1260 ∈ [0, dur]；跨零点 bar clock+1440-1260 ∈ [0, dur]
      const pos = early ? clock + 1440 - s.startClock : clock - s.startClock;
      if (pos >= 0 && pos <= s.endClock - s.startClock) return acc + pos;
    } else if (!night && !early) {
      if (clock >= s.startClock && clock <= s.endClock) return acc + (clock - s.startClock);
    }
    acc += s.endClock - s.startClock;
  }
  return null; // 落在休盘/非交易时段
}

/** 时钟分钟（相对某日 0 点，可为 >1440）→ "HH:MM"。 */
export function fmtClock(clock: number): string {
  const m = ((Math.round(clock) % 1440) + 1440) % 1440;
  return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
}

export interface TradingDayWindow {
  start: number;
  end: number;
  /** 交易日 0 点（epoch ms，本地自然日）。 */
  base: number;
  label: string;
}

/** 交易日历不可用时的「前一工作日」近似：跳过周六/周日。
 *  只用于夜盘起点；节假日多算的空区间没有 bar，不影响过滤结果。 */
function _previousBusinessDay(day: Date): Date {
  const cursor = new Date(day.getFullYear(), day.getMonth(), day.getDate());
  cursor.setDate(cursor.getDate() - 1);
  while (cursor.getDay() === 0 || cursor.getDay() === 6) {
    cursor.setDate(cursor.getDate() - 1);
  }
  return cursor;
}

/** 由「交易日 0 点」构造交易日窗口（start/end/label）。
 *
 * 后端 `/api/market/instruments` 的 `day_start` 是目标交易日（盘前/休市时可能
 * 已回退上一交易日），前端列表/详情都应以它为基准构造**同一窗口**，而不是各自
 * 用 `now` 推当前交易日——否则盘前会按当天窗口过滤，丢掉后端返回的上一交易日序列。
 *
 * `base` 必须是本地交易日 0 点（`parseDayStart` / `currentTradingDay` 的 base）。
 * 夜盘品种起点在**前一工作日** 21:00（周五夜盘 → 周一交易日，起点仍是周五 21:00，
 * 不能简单用 `base - 3h`，否则会落到周日 21:00 漏掉周五夜盘）；
 * 无夜盘 = `base + 日盘开始`。
 */
export function tradingDayWindow(symbol: string, base: number): TradingDayWindow {
  const day = new Date(base);
  // 归一化到本地自然日 0 点，避免调用方传入带时分秒的 epoch。
  const dayStart = new Date(day.getFullYear(), day.getMonth(), day.getDate()).getTime();
  const spans = tradingSpans(symbol);
  const first = spans[0];
  const last = spans[spans.length - 1];
  const nightStart = _previousBusinessDay(day);
  const start = first.night
    ? nightStart.getTime() + first.startClock * 60_000
    : dayStart + first.startClock * 60_000;
  const end = dayStart + last.endClock * 60_000;
  return {
    start,
    end,
    base: dayStart,
    label: `${day.getMonth() + 1}/${day.getDate()}`,
  };
}

/** 当前（或最近一个）交易日的 0 点与起止（epoch ms）。
 * 夜盘品种 **21:00 夜盘开盘**才归属下一自然日的交易日（主流期货软件口径）；
 * 20:00–20:59 日盘收盘后仍属当前交易日。
 */
export function currentTradingDay(
  symbol: string,
  now: Date = new Date(),
): TradingDayWindow {
  const night = isNightSymbol(symbol);
  const m = now.getHours() * 60 + now.getMinutes();
  let day = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  // 21:00 夜盘开盘才切下一交易日；20:00–20:59 仍是当前交易日（勿改回 20 点）。
  if (night && m >= 21 * 60) day = new Date(day.getTime() + 86_400_000);
  return tradingDayWindow(symbol, day.getTime());
}

/** 后端 `day_start`（交易日字符串）→ 本地交易日 0 点（epoch ms）；非法返回 null。
 *
 * ❌ 不要直接用 `new Date("YYYY-MM-DD")`：按规范它会被当作 **UTC 0 点**，在东八区
 * 会落到前一日 08:00，导致窗口整体错一天。这里只取日期部分并用本地 `Date` 构造，
 * 同时兼容 `YYYY-MM-DD`、空格 / `T` 分隔（后端可能带时间部分）。
 */
export function parseDayStart(value: string | null | undefined): number | null {
  if (typeof value !== "string") return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(value.trim());
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const date = Number(match[3]);
  const parsed = new Date(year, month - 1, date);
  // 拒绝 2026-02-31 这类会滚到下一月的非法日期。
  if (
    parsed.getFullYear() !== year ||
    parsed.getMonth() !== month - 1 ||
    parsed.getDate() !== date
  ) {
    return null;
  }
  return parsed.getTime();
}

/** 本地时间字符串 → epoch ms；非法返回 null。
 *
 * 兼容后端 pandas `str(Timestamp)` 的空格格式（`YYYY-MM-DD HH:mm:ss`）与 ISO `T`。
 * 两者都按**本地时间**解释（容器 TZ=Asia/Shanghai）；带时区后缀的字符串回退
 * 标准 `Date.parse`。❌ 不要让 V8 以外的浏览器解析空格格式（会 NaN 丢点）。
 */
export function parseLocalTimestamp(value: string): number | null {
  if (typeof value !== "string") return null;
  const match =
    /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?$/.exec(value.trim());
  if (!match) {
    const fallback = Date.parse(value);
    return Number.isFinite(fallback) ? fallback : null;
  }
  const year = Number(match[1]);
  const month = Number(match[2]);
  const date = Number(match[3]);
  const hour = match[4] === undefined ? 0 : Number(match[4]);
  const minute = match[5] === undefined ? 0 : Number(match[5]);
  const second = match[6] === undefined ? 0 : Number(match[6]);
  const parsed = new Date(year, month - 1, date, hour, minute, second);
  if (
    parsed.getFullYear() !== year ||
    parsed.getMonth() !== month - 1 ||
    parsed.getDate() !== date ||
    parsed.getHours() !== hour ||
    parsed.getMinutes() !== minute ||
    parsed.getSeconds() !== second
  ) {
    return null;
  }
  return parsed.getTime();
}

/** 品种集合的**当前交易日签名**：任一品种交易日（含夜盘 21:00 切换）变化即变化。
 *
 * 用途：行情列表长驻（KeepAlive/后台标签页）跨日时，快照里的 `today_ts` 仍是上一交易日，
 * 页面靠 60s 巡检本签名决定是否重拉品种/走势。`symbol:` 前缀让品种集合变化也能被检出。
 * 纯函数，`now` 供单测注入。
 */
export function tradingDaySignature(symbols: readonly string[], now: Date = new Date()): string {
  return symbols.map((symbol) => `${symbol}:${currentTradingDay(symbol, now).label}`).join(",");
}
