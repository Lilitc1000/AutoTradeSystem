/** 成本版本展示格式化（页面与卡片组件共用）。
 *
 *  口径约束：
 *  - 费率口径可读：成交额比例显示“0.01%（成交额 · 万分之 1）”，固定费显示“3 元/手”，
 *    缺桶显示“未配置（将阻断）”，不得用 `—` 混淆“不适用”；
 *  - Decimal 字符串只做展示去尾零，不转数值回传；
 *  - 语义色令牌：基准=warn，已校准=success，规则=accent，手工=中性。
 */
import type {
  CommissionMode,
  CostProfileVersionView,
  CostSource,
  SlippageMode,
} from "../../../api/cost_profiles";

export type FeeBucket = "open" | "close" | "close_today" | "close_yesterday";

export interface FeeCell {
  text: string;
  /** true = 该桶未配置（将阻断），需要警示色。 */
  missing: boolean;
}

export const FEE_BUCKETS: { key: FeeBucket; label: string }[] = [
  { key: "open", label: "开仓" },
  { key: "close", label: "平仓" },
  { key: "close_today", label: "平今" },
  { key: "close_yesterday", label: "平昨" },
];

export const MODE_OPTIONS: { label: string; value: CommissionMode }[] = [
  { label: "按手（元/手）", value: "PER_LOT" },
  { label: "按成交额（比例）", value: "BY_NOTIONAL" },
  { label: "按手 + 按成交额", value: "PER_LOT_PLUS_NOTIONAL" },
];

export const SOURCE_OPTIONS: { label: string; value: CostSource }[] = [
  { label: "交易所基准", value: "EXCHANGE_DEFAULT" },
  { label: "交易所规则", value: "EXCHANGE_RULE" },
  { label: "券商结算单", value: "BROKER_SETTLEMENT" },
  { label: "手工录入", value: "MANUAL" },
];

export const SLIPPAGE_OPTIONS: { label: string; value: SlippageMode }[] = [
  { label: "无（0）", value: "NONE" },
  { label: "按跳（最小变动价位）", value: "TICKS" },
  { label: "按 bps", value: "BPS" },
];

const BUCKET_FIELDS: Record<
  FeeBucket,
  { perLot: keyof CostProfileVersionView; rate: keyof CostProfileVersionView }
> = {
  open: { perLot: "open_per_lot", rate: "open_rate" },
  close: { perLot: "close_per_lot", rate: "close_rate" },
  close_today: { perLot: "close_today_per_lot", rate: "close_today_rate" },
  close_yesterday: { perLot: "close_yesterday_per_lot", rate: "close_yesterday_rate" },
};

export function modeText(mode: CommissionMode): string {
  switch (mode) {
    case "PER_LOT":
      return "按手";
    case "BY_NOTIONAL":
      return "按成交额";
    case "PER_LOT_PLUS_NOTIONAL":
      return "按手 + 按额";
    default:
      return String(mode);
  }
}

export function sourceText(source: CostSource): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "交易所基准";
    case "EXCHANGE_RULE":
      return "交易所规则";
    case "BROKER_SETTLEMENT":
      return "券商结算单";
    case "MANUAL":
      return "手工录入";
    default:
      return String(source);
  }
}

/** 校准状态：把“来源”翻译成用户能判断费率是否可信的短语。 */
export function calibrationText(source: CostSource): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "基准未校准";
    case "EXCHANGE_RULE":
      return "规则";
    case "BROKER_SETTLEMENT":
      return "已校准";
    case "MANUAL":
      return "手工";
    default:
      return String(source);
  }
}

/** 来源 + 校准状态合并文案：同义后缀不重复（手工录入 / 手工、交易所规则 / 规则）。 */
export function sourceNote(source: CostSource): string {
  const label = sourceText(source);
  const calibration = calibrationText(source);
  return label.includes(calibration) ? label : `${label}（${calibration}）`;
}

/** 语义色令牌：基准=warn，已校准=success（不是跌绿），规则=accent，手工=中性。 */
export function calibrationTone(source: CostSource): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "source-warn";
    case "EXCHANGE_RULE":
      return "source-info";
    case "BROKER_SETTLEMENT":
      return "source-success";
    default:
      return "source-neutral";
  }
}

/** 去掉 Decimal 字符串的无意义尾零（仅在小数点时处理，避免把 100 变成 1）。 */
export function trimDecimal(value: string): string {
  if (!value.includes(".")) return value;
  return value.replace(/0+$/, "").replace(/\.$/, "");
}

export function fixedFeeText(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "未配置（将阻断）";
  return `${trimDecimal(String(value))} 元/手`;
}

/** 比例费率 → “0.01%（成交额 · 万分之 1）”；不再裸展示 0.0001。 */
export function rateText(value: string): string {
  const num = Number(value);
  if (!Number.isFinite(num)) return `${value}（成交额）`;
  const pct = Number((num * 100).toFixed(6));
  const wan = Number((num * 10000).toFixed(6));
  return `${pct}%（成交额 · 万分之 ${trimDecimal(String(wan))}）`;
}

export function ratePct(value: string | null): string {
  if (value === null || value === "") return "--";
  const num = Number(value);
  if (!Number.isFinite(num)) return value;
  return `${Number((num * 100).toFixed(4))}%`;
}

/** 桶展示：按手续费模式判断字段是否适用；适用但为空 → fail-closed 警示。 */
export function bucketCell(profile: CostProfileVersionView, bucket: FeeBucket): FeeCell {
  const field = BUCKET_FIELDS[bucket];
  const usePerLot = profile.commission_mode !== "BY_NOTIONAL";
  const useRate = profile.commission_mode !== "PER_LOT";
  const perLot = usePerLot ? (profile[field.perLot] as string | null) : null;
  const rate = useRate ? (profile[field.rate] as string | null) : null;
  const hasPerLot = perLot !== null && perLot !== "";
  const hasRate = rate !== null && rate !== "";

  if (usePerLot && !useRate) {
    return hasPerLot
      ? { text: fixedFeeText(perLot), missing: false }
      : { text: "未配置（将阻断）", missing: true };
  }
  if (!usePerLot) {
    return hasRate
      ? { text: rateText(rate as string), missing: false }
      : { text: "未配置（将阻断）", missing: true };
  }

  const parts: string[] = [];
  if (hasPerLot) parts.push(fixedFeeText(perLot));
  if (hasRate) parts.push(rateText(rate as string));
  if (parts.length === 0) return { text: "未配置（将阻断）", missing: true };
  if (!hasPerLot || !hasRate) {
    parts.push("未配置（将阻断）");
    return { text: parts.join(" + "), missing: true };
  }
  return { text: parts.join(" + "), missing: false };
}

export function brokerFeeText(value: string | null): string {
  if (value === null || value === "") return "0 元/手（未设置）";
  return `${trimDecimal(String(value))} 元/手`;
}

export function marginText(profile: CostProfileVersionView): string {
  const parts = [`交易所 ${ratePct(profile.margin_exchange_rate)}`];
  if (profile.margin_broker_rate) parts.push(`券商 ${ratePct(profile.margin_broker_rate)}`);
  if (profile.margin_holiday_rate) parts.push(`节假日 ${ratePct(profile.margin_holiday_rate)}`);
  return parts.join(" / ");
}

export function slippageText(profile: CostProfileVersionView): string {
  if (profile.slippage_mode === "NONE") return "无（0）";
  const value = trimDecimal(String(profile.slippage_value ?? "0"));
  return profile.slippage_mode === "TICKS" ? `${value} 跳` : `${value} bps`;
}
