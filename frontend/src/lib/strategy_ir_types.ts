/** 策略 IR 草稿的类型、周期常量与可读文案（纯数据与纯函数）。
 *
 *  职责：定义向导与详情页共享的时间周期/操作数/动作枚举、标签表与
 *  「指标参数默认值」规则；不放条件树结构或构建逻辑。
 *
 *  关键约束：
 *  - 执行周期只允许 {1m,3m,5m,15m}，评估周期可到 day；
 *  - 指标默认参数是预览与 IR 的唯一来源，缺失参数按指标默认值补齐，
 *    不能静默回退成 period=1。
 */

import { intValue, numValue } from "./strategy_ir_utils";

export type Timeframe = "1m" | "3m" | "5m" | "15m" | "30m" | "60m" | "4h" | "day";
export type ExecutionTimeframe = "1m" | "3m" | "5m" | "15m";
export type PresetKind = "single" | "direction" | "multi";
export type StageAction =
  | "WATCH"
  | "OPEN_LONG"
  | "OPEN_SHORT"
  | "CLOSE_LONG"
  | "CLOSE_SHORT"
  | "CLOSE";
export type CmpOp = "GT" | "GTE" | "LT" | "LTE" | "EQ" | "NE" | "CROSS_OVER" | "CROSS_UNDER";
export type OperandKind = "BAR_FIELD" | "INDICATOR" | "CONST" | "PARAM" | "POSITION";

export const TIMEFRAMES: Timeframe[] = ["1m", "3m", "5m", "15m", "30m", "60m", "4h", "day"];
export const EXECUTION_TIMEFRAMES: ExecutionTimeframe[] = ["1m", "3m", "5m", "15m"];
export const TIMEFRAME_MINUTES: Record<Timeframe, number> = {
  "1m": 1,
  "3m": 3,
  "5m": 5,
  "15m": 15,
  "30m": 30,
  "60m": 60,
  "4h": 240,
  day: 1440,
};

export const TIMEFRAME_LABEL: Record<Timeframe, string> = {
  "1m": "1 分钟",
  "3m": "3 分钟",
  "5m": "5 分钟",
  "15m": "15 分钟",
  "30m": "30 分钟",
  "60m": "60 分钟",
  "4h": "4 小时",
  day: "日线",
};

export const CMP_LABEL: Record<CmpOp, string> = {
  GT: "大于",
  GTE: "大于等于",
  LT: "小于",
  LTE: "小于等于",
  EQ: "等于",
  NE: "不等于",
  CROSS_OVER: "上穿",
  CROSS_UNDER: "下穿",
};

export const BAR_FIELD_LABEL: Record<string, string> = {
  open: "开盘价",
  high: "最高价",
  low: "最低价",
  close: "收盘价",
  volume: "成交量",
};

export const POSITION_FIELD_LABEL: Record<string, string> = {
  quantity: "持仓数量",
  net_direction: "净方向",
  unrealized_pct: "浮动盈亏%",
  ownership_rule: "归属规则",
};

export const STAGE_ACTION_LABEL: Record<StageAction, string> = {
  WATCH: "观察",
  OPEN_LONG: "开多",
  OPEN_SHORT: "开空",
  CLOSE_LONG: "平多",
  CLOSE_SHORT: "平空",
  CLOSE: "平仓",
};

export const PRESET_LABEL: Record<PresetKind, string> = {
  single: "单周期",
  direction: "方向+触发",
  multi: "多阶段",
};

const DEFAULT_INDICATOR_PARAMS: Record<string, Record<string, number | string>> = {
  sma: { period: 20 },
  ema: { period: 20 },
  atr: { period: 14 },
  rsi: { period: 14 },
  macd: { fast: 12, slow: 26, signal: 9 },
  boll: { period: 20, std: 2, band: "middle" },
  volume_ma: { period: 20 },
};

export interface IndicatorSpec {
  value: string;
  label: string;
  params: string[];
}

export const INDICATOR_SPECS: IndicatorSpec[] = [
  { value: "sma", label: "均线 MA", params: ["period"] },
  { value: "ema", label: "指数均线 EMA", params: ["period"] },
  { value: "rsi", label: "RSI", params: ["period"] },
  { value: "atr", label: "ATR", params: ["period"] },
  { value: "macd", label: "MACD", params: ["fast", "slow", "signal"] },
  { value: "boll", label: "布林带", params: ["period", "std", "band"] },
  { value: "volume_ma", label: "成交量均线", params: ["period"] },
];

/** 条件树叶子上限与阶段链长度上限（前端可判定部分，后端仍复核）。 */
export const MAX_CONDITION_LEAVES = 24;
export const MAX_STAGES = 6;

export function isTimeframe(value: string): value is Timeframe {
  return (TIMEFRAMES as string[]).includes(value);
}

export function isExecutionTimeframe(value: string): value is ExecutionTimeframe {
  return (EXECUTION_TIMEFRAMES as string[]).includes(value);
}

export function timeframeOptions(includeAll = true): { label: string; value: string }[] {
  const list = includeAll ? TIMEFRAMES : EXECUTION_TIMEFRAMES;
  return list.map((value) => ({ label: TIMEFRAME_LABEL[value], value }));
}

export function sortTimeframes(values: Iterable<string>): string[] {
  return [...new Set(values)]
    .filter((value) => isTimeframe(value))
    .sort((a, b) => TIMEFRAME_MINUTES[a as Timeframe] - TIMEFRAME_MINUTES[b as Timeframe]);
}

export function defaultIndicatorParams(name: string): Record<string, number | string> {
  return { ...(DEFAULT_INDICATOR_PARAMS[name] ?? { period: 20 }) };
}

/** 单个指标参数默认值；编辑框与预览/IR 共用，避免「预览 MA20、输入框 0」不一致。 */
export function indicatorParamDefault(name: string, key: string): number | string {
  const defaults = DEFAULT_INDICATOR_PARAMS[name] ?? { period: 20 };
  return defaults[key] ?? (key === "band" ? "middle" : 1);
}

/** 指标展示名：MA20 / MACD(12,26,9) / BOLL中轨(20,2)。 */
export function indicatorLabel(name: string, params: Record<string, number | string>): string {
  if (name === "sma" || name === "ema") {
    const prefix = name === "sma" ? "MA" : "EMA";
    return `${prefix}${intValue(params.period, 20)}`;
  }
  if (name === "rsi") return `RSI${intValue(params.period, 14)}`;
  if (name === "atr") return `ATR${intValue(params.period, 14)}`;
  if (name === "volume_ma") return `VMA${intValue(params.period, 20)}`;
  if (name === "macd") {
    return `MACD(${intValue(params.fast, 12)},${intValue(params.slow, 26)},${intValue(params.signal, 9)})`;
  }
  if (name === "boll") {
    const band = String(params.band ?? "middle");
    const bandLabel = band === "upper" ? "上轨" : band === "lower" ? "下轨" : "中轨";
    return `BOLL${bandLabel}(${intValue(params.period, 20)},${numValue(params.std, 2)})`;
  }
  return name;
}

/** IR 条件/操作数在只读展示层的通用类型（后端返回结构，非前端自造）。 */
export interface IrOperand {
  kind: string;
  [key: string]: unknown;
}

export interface IrCondition {
  op: string;
  args?: IrCondition[];
  arg?: IrCondition;
  left?: IrOperand;
  cmp?: string;
  right?: IrOperand;
}
