/** 展示格式化纯函数：空值兜底与数值解析的唯一实现。
 *
 *  语义不同的展示策略保留独立命名，禁止硬合并（硬合并会改变文案/精度）：
 *  - `fmt`：千分位 + 固定小数（金额/价格/数量通用）；
 *  - `fmtPct`：百分比，正数带 `+`、固定两位、无千分位；
 *  - `fmtFixed`：固定小数、无千分位（指标值专用；大数不加分组）；
 *  - `formatGrouped`：千分位底层，供 `fmtPrice` 按 tick 精度复用；
 *  - `groupedInputText` / `parseGroupedInput`：数字输入框的千分位展示与解析；
 *  - `formatDateTime`：完整日期时间 `YYYY-MM-DD HH:mm:ss`（本地墙钟）；
 *  - `changeClass`：涨跌色（红涨绿跌；0/null 灰）。
 *
 *  ⚠️ `fmt` 与 `fmtFixed` 只差千分位：指标值（如 MACD/成交量）沿用 `fmtFixed`，
 *  不要为“统一”改成 `fmt`，否则大数值展示会多出逗号。
 */

/** 数值解析：null/undefined/空串/非有限数 → null（各格式化函数统一兜底为 `--`）。 */
export function toFiniteNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 千分位数字文本；`minDigits`/`maxDigits` 不同时可用于“去无意义尾零”。 */
export function formatGrouped(num: number, minDigits: number, maxDigits: number): string {
  return num.toLocaleString("zh-CN", {
    minimumFractionDigits: minDigits,
    maximumFractionDigits: maxDigits,
  });
}

/** 数值格式化：千分位 + 固定小数位。 */
export function fmt(value: number | string | null | undefined, digits = 2): string {
  const num = toFiniteNumber(value);
  if (num === null) return "--";
  return formatGrouped(num, digits, digits);
}

/** 涨跌幅带符号（固定两位小数，不加千分位）。 */
export function fmtPct(value: number | string | null | undefined): string {
  const num = toFiniteNumber(value);
  if (num === null) return "--";
  return `${num > 0 ? "+" : ""}${num.toFixed(2)}%`;
}

/** 固定小数位、无千分位（指标值专用；与 `fmt` 的差异见文件头）。 */
export function fmtFixed(value: number | null, digits = 2): string {
  const num = toFiniteNumber(value);
  if (num === null) return "--";
  return num.toFixed(digits);
}

/** 涨跌色类（红涨绿跌；0/null 平盘灰）。 */
export function changeClass(value: number | null | undefined): string {
  if (value === null || value === undefined || value === 0) return "text-flat";
  return value > 0 ? "text-up" : "text-down";
}

/** 数字输入框的千分位展示（NInputNumber `format`）：null/非法 → 空串，保留最多 `maxDigits` 位小数。 */
export function groupedInputText(value: number | null, maxDigits = 6): string {
  if (value === null || !Number.isFinite(value)) return "";
  return value.toLocaleString("zh-CN", {
    minimumFractionDigits: 0,
    maximumFractionDigits: maxDigits,
  });
}

/** 数字输入框的千分位解析（NInputNumber `parse`）：去除分组逗号后再解析，空串 → null。 */
export function parseGroupedInput(text: string): number | null {
  const cleaned = text.replace(/,/g, "").trim();
  if (cleaned === "") return null;
  const parsed = Number(cleaned);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 完整日期时间 `YYYY-MM-DD HH:mm:ss`（浏览器本地墙钟，容器 TZ=Asia/Shanghai）。
 *  空值返回 `emptyText`（默认 `-`）；非法值原样回显（不伪造时间）。 */
export function formatDateTime(value: string | null | undefined, emptyText = "-"): string {
  if (!value) return emptyText;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}
