/** 回测任务区间展示与日期范围校验（R-11.3，纯函数）。
 *
 *  约束：
 *  - 后端 `start_date/end_date` 是 ISO datetime；列表/详情只展示完整日期 `YYYY-MM-DD`，
 *    按浏览器本地时区取日（与 `localReceiveTime` 口径一致，不手写 +8）；
 *  - 缺失/空串统一 `--`（任务明确要求，不复用柜台时间的“未知”）；
 *  - 新建表单的值是 `YYYY-MM-DD` 字符串，可直接做字典序比较，开始晚于结束必须阻止。
 */

function _pad(value: number): string {
  return String(value).padStart(2, "0");
}

/** 单端日期：合法 ISO → 本地 `YYYY-MM-DD`；非法原样；空 → `--`。
 *  纯 `YYYY-MM-DD` 视为日历日直接返回，避免被 Date 按 UTC 解析后跨时区偏移。 */
export function formatRunDate(value: string | null | undefined): string {
  if (value === null || value === undefined) return "--";
  const text = value.trim();
  if (text === "") return "--";
  if (/^\d{4}-\d{2}-\d{2}$/.test(text)) return text;
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return text;
  return `${date.getFullYear()}-${_pad(date.getMonth() + 1)}-${_pad(date.getDate())}`;
}

/** 回测区间文案：双端、单端或缺失（`--`）。 */
export function formatRunRange(
  start: string | null | undefined,
  end: string | null | undefined,
): string {
  const from = formatRunDate(start);
  const to = formatRunDate(end);
  if (from === "--" && to === "--") return "--";
  if (from === "--") return `${to} 前`;
  if (to === "--") return `${from} 起`;
  return `${from} ~ ${to}`;
}

/** 校验可选日期区间：逆序返回中文提示，合法/留空返回 null。 */
export function validateDateRange(
  start: string | null | undefined,
  end: string | null | undefined,
): string | null {
  if (!start || !end) return null;
  return start > end ? "开始日期不能晚于结束日期" : null;
}
