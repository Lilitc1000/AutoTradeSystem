/** 期货品种交易时段表（分时图固定 x 轴 + 交易日计算）。

规则依据（上期所官方交易时间 + 交易所公告）：
- **夜盘属于下一个交易日**：周一 21:00 的夜盘算「周二」交易日，与周二日盘合并为
  一个完整交易日。故有夜盘品种的交易日 = 前一自然日 21:00 → 当日日盘收盘。
- 夜盘收盘三档：
  * 21:00-23:00：多数黑色/化工/农产品（rb hc ru bu fu sp lu nr i j jm 等）
  * 21:00-次日 01:00：有色金属（cu al zn pb ni sn ss ao bc 等）
  * 21:00-次日 02:30：贵金属与原油（au ag sc）
- 无夜盘：中金所全部（IF IC IH IM T TF TS TL）、线材 wr、集运指数 ec 等——
  交易日即当日日盘。
- 日盘：商品 09:00-10:15 / 10:30-11:30 / 13:30-15:00；
  中金所股指 09:30-11:30 / 13:00-15:00。
- 周五晚无夜盘（次日休市）；法定节假日前一晚无夜盘。

时段用「距交易日 0 点的分钟数」表示：夜盘在前一自然日（负数，21:00 = -180），
跨午夜的收盘用 >1440（如次日 02:30 = 1590）。
*/

export interface TimeSpan {
  start: number; // 0 = 交易日 0 点；夜盘为负（21:00 → -180）
  end: number; // 次日凌晨用 >1440（02:30 → 1590）
}

const H = (h: number, m = 0) => h * 60 + m;

/** 夜盘到次日 01:00（有色金属）。 */
const NIGHT_0100 = new Set(["cu", "al", "zn", "pb", "ni", "sn", "ss", "ao", "bc", "ad"]);
/** 夜盘到次日 02:30（贵金属 + 原油）。 */
const NIGHT_0230 = new Set(["au", "ag", "sc"]);
/** 无夜盘品种。 */
const NO_NIGHT = new Set([
  "IF", "IC", "IH", "IM", "T", "TF", "TS", "TL", // 中金所
  "wr", "ec", // 线材、集运指数（欧线）
]);
/** 中金所（09:30 开盘）。 */
const CFFEX = new Set(["IF", "IC", "IH", "IM", "T", "TF", "TS", "TL"]);

/** 品种交易日内的时段序列：夜盘在前（负分钟），日盘在后。 */
export function tradingSpans(symbol: string): TimeSpan[] {
  const day: TimeSpan[] = CFFEX.has(symbol)
    ? [
        { start: H(9, 30), end: H(11, 30) },
        { start: H(13, 0), end: H(15, 0) },
      ]
    : [
        { start: H(9, 0), end: H(10, 15) },
        { start: H(10, 30), end: H(11, 30) },
        { start: H(13, 30), end: H(15, 0) },
      ];
  if (NO_NIGHT.has(symbol)) return day;
  const end = NIGHT_0230.has(symbol) ? H(26, 30) : NIGHT_0100.has(symbol) ? H(25, 0) : H(23, 0);
  return [{ start: -H(3, 0), end }, ...day]; // 夜盘：前一自然日 21:00 起
}

/** 指定自然日所属交易日的起止（epoch ms）。
 * 有夜盘品种：从前一自然日 21:00 起（如查 10/24 → 10/23 21:00 起）。
 */
export function tradingDayRange(symbol: string, date: Date): { start: number; end: number } {
  const base = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  const spans = tradingSpans(symbol);
  return {
    start: base + spans[0].start * 60_000,
    end: base + spans[spans.length - 1].end * 60_000,
  };
}

/** 当前时刻所属交易日的起止（用于取「最后交易日」数据）。
 * 夜盘（当日凌晨 0 点后 或 前一晚 21:00 后）归属下一自然日的交易日。
 */
export function currentTradingDay(
  symbol: string,
  now: Date = new Date(),
): { start: number; end: number; label: string } {
  const spans = tradingSpans(symbol);
  const hasNight = spans[0].start < 0;
  const m = now.getHours() * 60 + now.getMinutes();
  let day = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (hasNight && m >= 21 * 60) {
    // 晚间 21:00 后的夜盘 → 归属「明日」交易日
    day = new Date(day.getTime() + 86_400_000);
  }
  const range = tradingDayRange(symbol, day);
  return { ...range, label: `${day.getMonth() + 1}/${day.getDate()}` };
}

/** x 轴刻度（各时段起止，epoch ms）。 */
export function sessionTicks(symbol: string, date: Date): number[] {
  const base = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  return tradingSpans(symbol).flatMap((s) => [base + s.start * 60_000, base + s.end * 60_000]);
}

/** x 轴范围（首个时段开始 ~ 最后时段结束）。 */
export function sessionRange(symbol: string, date: Date): { min: number; max: number } {
  const base = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  const spans = tradingSpans(symbol);
  return { min: base + spans[0].start * 60_000, max: base + spans[spans.length - 1].end * 60_000 };
}
