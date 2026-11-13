/** P2-05 柜台时间 / 本地接收时间展示（纯函数）。
 *
 *  契约（后端工作区）：
 *  - 订单 `broker_insert_time` = CTP `InsertTime` 原样（HH:MM:SS），
 *    `broker_trading_day` = CTP `TradingDay` 原样（YYYYMMDD）；
 *  - 订单/成交 `created_at` = 本地接收/建单时间；
 *  - 成交 `ts` = 柜台成交时间。
 *
 *  约束：
 *  - 柜台时间**不换算**：不拼时区、不把 HH:MM:SS + TradingDay 推成本地时刻，
 *    只做字符串展示；缺一个字段时展示可得的另一半，全缺为“未知”；
 *  - 本地接收时间才是本地时刻，按浏览器本地时区展示；
 *  - 任何缺失/空串统一“未知”，不得用 `--` 或 0 冒充。
 */

export const UNKNOWN_TIME_TEXT = "未知";

function _text(value: string | null | undefined): string | null {
  if (value === null || value === undefined) return null;
  const text = value.trim();
  return text === "" ? null : text;
}

/** 柜台订单时间：`TradingDay InsertTime` 原样拼接（不做日期/时区换算）。 */
export function brokerOrderTime(
  insertTime: string | null | undefined,
  tradingDay: string | null | undefined,
): string {
  const parts = [_text(tradingDay), _text(insertTime)].filter(
    (item): item is string => item !== null,
  );
  return parts.length > 0 ? parts.join(" ") : UNKNOWN_TIME_TEXT;
}

/** 柜台成交时间：去掉 ISO 的 `T`/时区后缀后原样展示，不换算。
 *  例：`2026-11-10T09:01:20+08:00` → `2026-11-10 09:01:20`。 */
export function brokerTradeTime(value: string | null | undefined): string {
  const text = _text(value);
  if (text === null) return UNKNOWN_TIME_TEXT;
  // 只做展示格式清洗：日期部分 + 时间部分，时区后缀原样丢弃（浏览器不做换算）。
  const match = text.match(
    /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$/,
  );
  if (match) return `${match[1]} ${match[2]}`;
  return text;
}

/** 本地接收时间：空 → “未知”；非法字符串原样返回，合法 ISO 按浏览器本地时区展示。 */
export function localReceiveTime(
  value: string | null | undefined,
  options: { seconds?: boolean } = {},
): string {
  const text = _text(value);
  if (text === null) return UNKNOWN_TIME_TEXT;
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return text;
  const p = (n: number) => String(n).padStart(2, "0");
  const base = `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ${p(
    date.getHours(),
  )}:${p(date.getMinutes())}`;
  return options.seconds ? `${base}:${p(date.getSeconds())}` : base;
}
