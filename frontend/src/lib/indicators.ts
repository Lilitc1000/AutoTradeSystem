/** 指标计算纯函数（P1）：主/副指标最新值——图表头部展示用（不依赖图表库内部状态）。
 *  与 klinecharts 绘制的线同参数同源；单测直接覆盖。 */

/** 简单移动平均。 */
export function sma(values: number[], period: number): number[] {
  const out: number[] = [];
  let sum = 0;
  for (let i = 0; i < values.length; i++) {
    sum += values[i];
    if (i >= period) sum -= values[i - period];
    out.push(i >= period - 1 ? sum / period : Number.NaN);
  }
  return out;
}

/** 指数移动平均。 */
export function ema(values: number[], period: number): number[] {
  const k = 2 / (period + 1);
  const out: number[] = [];
  let prev = Number.NaN;
  for (let i = 0; i < values.length; i++) {
    if (i === 0) {
      prev = values[0];
      out.push(prev);
      continue;
    }
    prev = values[i] * k + prev * (1 - k);
    out.push(prev);
  }
  return out;
}

/** 布林带（中轨 SMA、上下轨 ±2σ）。 */
export function boll(values: number[], period = 20, mult = 2): { mid: number[]; up: number[]; low: number[] } {
  const mid = sma(values, period);
  const up: number[] = [];
  const low: number[] = [];
  for (let i = 0; i < values.length; i++) {
    if (i < period - 1 || Number.isNaN(mid[i])) {
      up.push(Number.NaN);
      low.push(Number.NaN);
      continue;
    }
    const slice = values.slice(i - period + 1, i + 1);
    const mean = mid[i];
    const variance = slice.reduce((acc, v) => acc + (v - mean) ** 2, 0) / period;
    const sigma = Math.sqrt(variance);
    up.push(mean + mult * sigma);
    low.push(mean - mult * sigma);
  }
  return { mid, up, low };
}

/** MACD（12,26,9）→ DIF / DEA / MACD 柱。 */
export function macd(values: number[], fast = 12, slow = 26, signal = 9): { dif: number[]; dea: number[]; bar: number[] } {
  const emaFast = ema(values, fast);
  const emaSlow = ema(values, slow);
  const dif = values.map((_, i) => emaFast[i] - emaSlow[i]);
  const dea = ema(dif, signal);
  const bar = dif.map((v, i) => (v - dea[i]) * 2);
  return { dif, dea, bar };
}

/** KDJ（9,3,3）。 */
export function kdj(highs: number[], lows: number[], closes: number[], period = 9): { k: number[]; d: number[]; j: number[] } {
  const k: number[] = [];
  const d: number[] = [];
  const j: number[] = [];
  let prevK = 50;
  let prevD = 50;
  for (let i = 0; i < closes.length; i++) {
    const start = Math.max(0, i - period + 1);
    const hh = Math.max(...highs.slice(start, i + 1));
    const ll = Math.min(...lows.slice(start, i + 1));
    const rsv = hh === ll ? 50 : ((closes[i] - ll) / (hh - ll)) * 100;
    const curK = (2 / 3) * prevK + (1 / 3) * rsv;
    const curD = (2 / 3) * prevD + (1 / 3) * curK;
    const curJ = 3 * curK - 2 * curD;
    k.push(curK);
    d.push(curD);
    j.push(curJ);
    prevK = curK;
    prevD = curD;
  }
  return { k, d, j };
}

/** RSI（6/12/24）。 */
export function rsi(values: number[], period: number): number[] {
  const out: number[] = [Number.NaN];
  let gain = 0;
  let loss = 0;
  for (let i = 1; i < values.length; i++) {
    const diff = values[i] - values[i - 1];
    const up = Math.max(diff, 0);
    const down = Math.max(-diff, 0);
    if (i <= period) {
      gain += up;
      loss += down;
      if (i === period) {
        gain /= period;
        loss /= period;
        out.push(loss === 0 ? 100 : 100 - 100 / (1 + gain / loss));
      } else {
        out.push(Number.NaN);
      }
    } else {
      gain = (gain * (period - 1) + up) / period;
      loss = (loss * (period - 1) + down) / period;
      out.push(loss === 0 ? 100 : 100 - 100 / (1 + gain / loss));
    }
  }
  return out;
}

/** 取数组最后一个有效值（NaN → null）。 */
export function last(values: number[]): number | null {
  for (let i = values.length - 1; i >= 0; i--) {
    if (!Number.isNaN(values[i])) return values[i];
  }
  return null;
}

/** 数字格式（指标值用，固定小数）。 */
export function fmtValue(value: number | null, digits = 2): string {
  if (value === null || !Number.isFinite(value)) return "--";
  return value.toFixed(digits);
}
