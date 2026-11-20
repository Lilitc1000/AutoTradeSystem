/** 期货品种交易时段表（分时图固定 x 轴 + 交易日计算）。

规则依据（交易所官方交易时间）：
- **夜盘属于下一个交易日**：周五 21:00 的夜盘算「下周一」交易日，与日盘合并。
  故有夜盘品种的交易日 = 前一交易日晚 21:00 → 当日日盘收盘（跨周末/节假日时
  夜盘在数个自然日前，**坐标换算不得依赖"前一自然日"假设**）。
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

/** 当前（或最近一个）交易日的 0 点与起止（epoch ms）。
 * 夜盘（前一晚 21:00 后）归属下一自然日的交易日。
 */
export function currentTradingDay(
  symbol: string,
  now: Date = new Date(),
): { start: number; end: number; base: number; label: string } {
  const night = isNightSymbol(symbol);
  const m = now.getHours() * 60 + now.getMinutes();
  let day = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (night && m >= 20 * 60) day = new Date(day.getTime() + 86_400_000); // 20 点后视作已进入「明日」夜盘
  const base = day.getTime(); // 交易日 0 点
  const spans = tradingSpans(symbol);
  const first = spans[0];
  const last = spans[spans.length - 1];
  // 起点：夜盘在前一自然日 21:00（base - 3h）；无夜盘 = base + 日盘开始
  const start = first.night
    ? base - (1440 - first.startClock) * 60_000
    : base + first.startClock * 60_000;
  const end = base + last.endClock * 60_000;
  return { start, end, base, label: `${day.getMonth() + 1}/${day.getDate()}` };
}

/** 品种集合的**当前交易日签名**：任一品种交易日（含夜盘 20:00 切换）变化即变化。
 *
 * 用途：行情列表长驻（KeepAlive/后台标签页）跨日时，快照里的 `today_ts` 仍是上一交易日，
 * 页面靠 60s 巡检本签名决定是否重拉品种/走势。`symbol:` 前缀让品种集合变化也能被检出。
 * 纯函数，`now` 供单测注入。
 */
export function tradingDaySignature(symbols: readonly string[], now: Date = new Date()): string {
  return symbols.map((symbol) => `${symbol}:${currentTradingDay(symbol, now).label}`).join(",");
}
