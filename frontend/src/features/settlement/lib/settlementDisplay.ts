/** 结算记录/详情的展示格式化与板块解析规则（页面与子组件共用）。
 *
 *  约束：
 *  - 空值统一 `--`，绝不渲染 null/undefined/NaN；
 *  - 未解析原因只映射后端有限枚举，不展示原文；
 *  - 只展示 parsed 且有内容的板块；unparsed 走中文 warning；absent 不渲染。
 */
import type {
  SettlementDetail,
  SettlementFormat,
  SettlementFundItem,
  SettlementSectionRow,
  SettlementSections,
} from "../../../api/settlements";

/** 完整日期时间 `YYYY-MM-DD HH:mm:ss`（文案规范：日期带年份、时间带秒）。 */
export function fmtTime(value: string): string {
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(
    d.getMinutes(),
  )}:${p(d.getSeconds())}`;
}

export function fmtDate(value: string): string {
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

export function isoDay(ts: number): string {
  const d = new Date(ts);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

export function formatLabel(format: SettlementFormat): string {
  return format === "ctp" ? "CTP 标准文本" : "标准 CSV";
}

/** 内部 source（ctp:<account_id>）映射为账号名；无映射显示友好标签。 */
export function sourceLabel(
  source: string,
  accounts: { id: number; name: string }[],
): string {
  const match = /^ctp:(\d+)$/.exec(source);
  if (!match) return source;
  const id = Number(match[1]);
  return accounts.find((item) => item.id === id)?.name ?? "CTP 柜台";
}

export type SectionKey =
  | "funds"
  | "cash_flows"
  | "trades"
  | "closes"
  | "positions"
  | "position_summary"
  | "delivery";

export interface SectionColumn {
  key: string;
  label: string;
  numeric?: boolean;
}

export interface VisibleSection {
  key: SectionKey;
  label: string;
  derived: boolean;
}

/** 固定板块顺序与中文名，与后端 CSV §7.3 一致；absent 不渲染。 */
export const SECTION_KEYS: SectionKey[] = [
  "funds",
  "cash_flows",
  "trades",
  "closes",
  "positions",
  "position_summary",
  "delivery",
];

export const SECTION_LABELS: Record<SectionKey, string> = {
  funds: "结算单资金状况",
  cash_flows: "出入金",
  trades: "成交明细",
  closes: "平仓明细",
  positions: "持仓明细",
  position_summary: "持仓汇总",
  delivery: "交割明细",
};

/** 表格列只放展示字段；金额/数量/价格列右对齐 + 等宽数字。 */
const SECTION_COLUMNS: Record<SectionKey, SectionColumn[]> = {
  funds: [],
  cash_flows: [
    { key: "date", label: "日期" },
    { key: "type", label: "类型" },
    { key: "amount", label: "金额", numeric: true },
  ],
  trades: [
    { key: "date", label: "日期" },
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "offset", label: "开平" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "price", label: "成交价", numeric: true },
    { key: "amount", label: "成交额", numeric: true },
    { key: "fee", label: "手续费", numeric: true },
    { key: "close_pnl", label: "平仓盈亏", numeric: true },
  ],
  closes: [
    { key: "date", label: "日期" },
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "open_price", label: "开仓价", numeric: true },
    { key: "price", label: "成交价", numeric: true },
    { key: "close_pnl", label: "平仓盈亏", numeric: true },
  ],
  positions: [
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "avg_price", label: "均价", numeric: true },
    { key: "settle_price", label: "结算价", numeric: true },
    { key: "margin", label: "保证金", numeric: true },
    { key: "position_pnl", label: "持仓盈亏", numeric: true },
  ],
  position_summary: [
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "avg_price", label: "均价", numeric: true },
    { key: "settle_price", label: "结算价", numeric: true },
    { key: "margin", label: "保证金", numeric: true },
    { key: "position_pnl", label: "持仓盈亏", numeric: true },
  ],
  delivery: [
    { key: "date", label: "日期" },
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "price", label: "价格", numeric: true },
    { key: "amount", label: "金额", numeric: true },
  ],
};

/** 未解析原因 → 面向用户的中文（后端 reason 有限枚举，不展示原文）。 */
const SECTION_REASON_LABELS: Record<string, string> = {
  header_unrecognized: "表头未识别，无法解析该板块",
  row_invalid: "部分行数据非法，已跳过",
  text_truncated: "原文内容不完整，无法解析该板块",
  unknown_section: "存在无法识别的板块标题",
};

/** 对账资金摘要的 cash key 以后端规范英文键为准；只映射已知项，未知 key 原样展示（不猜字段）。 */
const CASH_KEY_LABELS: Record<string, string> = {
  margin: "保证金占用",
  // 与后端 `_FUND_LABELS.balance` 保持一致，避免同一字段两处不同译名。
  balance: "期末结存",
  available: "可用资金",
  commission: "手续费",
  equity: "客户权益",
};

export function cashLabel(key: string): string {
  return CASH_KEY_LABELS[key.toLowerCase()] ?? key;
}

const DIRECTION_LABELS: Record<string, string> = { LONG: "多", SHORT: "空", UNKNOWN: "未知" };
const OFFSET_LABELS: Record<string, string> = {
  OPEN: "开仓",
  CLOSE: "平仓",
  CLOSE_TODAY: "平今",
  CLOSE_YESTERDAY: "平昨",
  UNKNOWN: "未知",
};

/** 空值统一 --；绝不把 null/undefined/NaN 渲染出来。 */
export function cellText(value: unknown): string {
  if (value === null || value === undefined) return "--";
  const text = typeof value === "string" ? value : String(value);
  if (!text.trim() || text === "NaN" || text === "null") return "--";
  return text;
}

function directionText(value: unknown): string {
  const key = String(value ?? "").trim().toUpperCase();
  if (DIRECTION_LABELS[key]) return DIRECTION_LABELS[key];
  if (["多", "买", "BUY", "B", "多头", "买入"].includes(key)) return "多";
  if (["空", "卖", "SELL", "S", "空头", "卖出"].includes(key)) return "空";
  return "未知";
}

function offsetText(value: unknown): string {
  const key = String(value ?? "").trim().toUpperCase().replaceAll(" ", "_");
  if (OFFSET_LABELS[key]) return OFFSET_LABELS[key];
  if (["开", "开仓", "O"].includes(key)) return "开仓";
  if (["平", "平仓", "C"].includes(key)) return "平仓";
  if (["平今", "平今仓"].includes(key)) return "平今";
  if (["平昨", "平昨仓"].includes(key)) return "平昨";
  return "未知";
}

export function tableColumns(key: SectionKey): SectionColumn[] {
  return SECTION_COLUMNS[key];
}

export function sectionRows(
  detail: SettlementDetail | null,
  key: SectionKey,
): SettlementSectionRow[] {
  const section = detail?.sections?.[key];
  if (!section || !("rows" in section)) return [];
  return Array.isArray(section.rows) ? section.rows : [];
}

export function fundsItems(detail: SettlementDetail | null): SettlementFundItem[] {
  const items = detail?.sections?.funds?.items;
  return Array.isArray(items) ? items : [];
}

export function sectionReasonText(reason: string): string {
  return SECTION_REASON_LABELS[reason] ?? "无法解析该板块";
}

function sectionHasContent(
  sections: SettlementSections | null | undefined,
  key: SectionKey,
): boolean {
  const section = sections?.[key];
  if (!section) return false;
  if (key === "funds") {
    const items = "items" in section ? section.items : null;
    return Array.isArray(items) && items.length > 0;
  }
  const rows = "rows" in section ? section.rows : null;
  return Array.isArray(rows) && rows.length > 0;
}

export function visibleSections(detail: SettlementDetail | null): VisibleSection[] {
  const sections = detail?.sections;
  if (!sections) return [];
  const out: VisibleSection[] = [];
  for (const key of SECTION_KEYS) {
    const section = sections[key];
    // 只显示 parsed 且有内容；unparsed 走下方 warning，absent 不显示。
    if (!section || section.status !== "parsed") continue;
    if (!sectionHasContent(sections, key)) continue;
    const derived =
      key === "positions" &&
      "derived_from" in section &&
      section.derived_from === "settlement_positions";
    out.push({
      key,
      label: derived ? `${SECTION_LABELS[key]}（来自导入留档）` : SECTION_LABELS[key],
      derived,
    });
  }
  return out;
}

export function unparsedSections(
  detail: SettlementDetail | null,
): { key: SectionKey; label: string; reason: string }[] {
  const sections = detail?.sections;
  if (!sections) return [];
  const out: { key: SectionKey; label: string; reason: string }[] = [];
  for (const key of SECTION_KEYS) {
    const section = sections[key];
    if (!section || section.status !== "unparsed") continue;
    out.push({
      key,
      label: SECTION_LABELS[key],
      reason: section.reason ? sectionReasonText(section.reason) : "原因未知",
    });
  }
  return out;
}

export function cellValue(row: SettlementSectionRow, key: string): string {
  const value = (row as Record<string, unknown>)[key];
  if (key === "direction") return directionText(value);
  if (key === "offset") return offsetText(value);
  return cellText(value);
}

/** funds 板块 parsed 且有明细时，其内容是对账摘要的超集，摘要不再重复展示。 */
export function fundsAvailable(detail: SettlementDetail | null): boolean {
  const funds = detail?.sections?.funds;
  return funds?.status === "parsed" && fundsItems(detail).length > 0;
}
