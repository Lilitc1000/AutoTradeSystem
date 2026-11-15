/** 回测参数扫描表单（B6.5 / R-11.7/11.8/11.9，纯函数）。
 *
 *  约束：
 *  - 基础参数只按内置 TREND_ATR 的窗口参数生成数字表单，禁止 JSON 文本域；
 *  - 扫描网格最多 2 个参数，值为逗号/空格分隔的正整数列表（值输入不接受 JSON）；
 *  - 网格组合校验：快线值 < 慢线值（含与基础参数交叉），ATR 窗口值 ≥ 2；
 *  - 品种由分组树选择，payload 只发品种代码；
 *  - R-11.9 本轮只有单信号周期；后端扫描未使用执行周期，前端不再放假控件，
 *    多周期扫描留 B8；
 *  - 日期范围可选，显式发送 null 表示全部历史（与新建回测口径一致）。
 *
 *  本文件不依赖 Vue/DOM，可直接单测；扫描弹窗只负责收集字符串并调用这里。
 */

import type { BacktestScanPayload } from "../api/backtest";
import { validateDateRange } from "./backtest_display";

/** 内置 TREND_ATR 的可扫描窗口参数（与后端 `TrendATRGenerator.__init__` 一致）。 */
export interface BuiltinScanParamField {
  key: "fast_window" | "slow_window" | "atr_window";
  label: string;
  defaultValue: number;
  min: number;
}

export const BUILTIN_SCAN_PARAM_FIELDS: readonly BuiltinScanParamField[] = [
  { key: "fast_window", label: "快线窗口", defaultValue: 10, min: 1 },
  { key: "slow_window", label: "慢线窗口", defaultValue: 30, min: 1 },
  { key: "atr_window", label: "ATR 窗口", defaultValue: 20, min: 2 },
];

export const MAX_SCAN_GRID_PARAMS = 2;

/** 网格行是表单原始字符串；提交前统一解析/校验。 */
export interface ScanGridRow {
  key: string;
  values: string;
}

function _isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function _number(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 以当前任务 config.params 为初值；缺失/非法时回落到内置策略默认值。 */
export function builtinScanParamDefaults(source: unknown): Record<string, number> {
  const raw = _isPlainObject(source) ? source : {};
  const out: Record<string, number> = {};
  for (const field of BUILTIN_SCAN_PARAM_FIELDS) {
    const value = _number(raw[field.key]);
    out[field.key] = value !== null && value >= field.min ? value : field.defaultValue;
  }
  return out;
}

/** 基础参数校验（整数、下限、快线 < 慢线）；返回第一条中文错误。 */
export function validateScanParams(values: Record<string, number | null>): string | null {
  for (const field of BUILTIN_SCAN_PARAM_FIELDS) {
    const value = values[field.key];
    if (value === null || value === undefined) return `请填写「${field.label}」`;
    if (!Number.isInteger(value)) return `「${field.label}」必须是整数`;
    if (value < field.min) return `「${field.label}」不能小于 ${field.min}`;
  }
  const fast = values.fast_window;
  const slow = values.slow_window;
  if (fast !== null && fast !== undefined && slow !== null && slow !== undefined && fast >= slow) {
    return "快线窗口必须小于慢线窗口";
  }
  return null;
}

/** 值列表：逗号/中文逗号/顿号/空格分隔的正整数；明确拒绝 JSON 文本。 */
export function parseScanValues(text: string): { values: number[]; error: string | null } {
  const raw = text.trim();
  if (!raw) return { values: [], error: "请至少填写一个值" };
  if (/[[\]{}"]/.test(raw)) {
    return { values: [], error: "不支持 JSON 文本；请用逗号分隔正整数（如 5, 10, 20）" };
  }
  const values: number[] = [];
  for (const token of raw.split(/[,，、\s]+/).filter(Boolean)) {
    const value = Number(token);
    if (!Number.isFinite(value) || !Number.isInteger(value) || value <= 0) {
      return { values: [], error: `「${token}」不是正整数` };
    }
    if (!values.includes(value)) values.push(value);
  }
  if (values.length === 0) return { values: [], error: "请至少填写一个值" };
  return { values, error: null };
}

/** 结构化网格行 → 后端 grid；空行忽略，重复参数/非法值给出中文错误。 */
export function buildScanGrid(rows: ScanGridRow[]): {
  grid: Record<string, number[]>;
  error: string | null;
} {
  const grid: Record<string, number[]> = {};
  let count = 0;
  for (const row of rows) {
    const key = row.key.trim();
    const rawValues = row.values.trim();
    if (!key && !rawValues) continue;
    const field = BUILTIN_SCAN_PARAM_FIELDS.find((item) => item.key === key);
    if (!field) return { grid: {}, error: "请选择扫描参数名" };
    if (key in grid) return { grid: {}, error: `参数「${field.label}」重复，请删除多余行` };
    const parsed = parseScanValues(rawValues);
    if (parsed.error) return { grid: {}, error: `${field.label}：${parsed.error}` };
    grid[key] = parsed.values;
    count += 1;
  }
  if (count === 0) return { grid: {}, error: "扫描参数不能为空" };
  if (count > MAX_SCAN_GRID_PARAMS) {
    return { grid: {}, error: `最多扫描 ${MAX_SCAN_GRID_PARAMS} 个参数` };
  }
  return { grid, error: null };
}

/** 网格取值与基础参数的组合校验（后端逐组合执行，非法组合必须在请求前拦下）。
 *
 *  - atr_window 任一扫描值 < 2 → 中文错误；
 *  - fast/slow 按实际出现的取值集合做笛卡尔积，任一 fast >= slow 即非法；
 *    仅一方在网格时，另一方取基础参数值。
 */
export function validateScanGridValues(
  grid: Record<string, number[]>,
  params: Record<string, number | null>,
): string | null {
  const atrValues = grid.atr_window;
  if (atrValues) {
    const invalid = atrValues.find((value) => value < 2);
    if (invalid !== undefined) {
      return `ATR 窗口扫描值不能小于 2（当前 ${invalid}）`;
    }
  }

  const fastValues = grid.fast_window ?? _paramList(params.fast_window);
  const slowValues = grid.slow_window ?? _paramList(params.slow_window);
  for (const fast of fastValues) {
    for (const slow of slowValues) {
      if (fast >= slow) {
        return `快线窗口扫描值 ${fast} 必须小于慢线窗口 ${slow}`;
      }
    }
  }
  return null;
}

function _paramList(value: number | null | undefined): number[] {
  return value === null || value === undefined ? [] : [value];
}

export interface ScanPayloadInput {
  symbols: string[];
  signalInterval: string;
  params: Record<string, number | null>;
  gridRows: ScanGridRow[];
  capital: string;
  riskPct: string;
  stopMultiplier: string;
  startDate: string | null;
  endDate: string | null;
}

/** 组装 `/api/backtest/scan` 请求；返回 error 时调用方不得发起请求。 */
export function buildScanPayload(input: ScanPayloadInput): {
  payload: BacktestScanPayload | null;
  error: string | null;
} {
  if (input.symbols.length === 0) return { payload: null, error: "请至少选择一个品种" };

  const capital = Number(input.capital);
  if (!Number.isFinite(capital) || capital <= 0) {
    return { payload: null, error: "初始资金必须大于 0" };
  }
  const risk = Number(input.riskPct);
  if (!Number.isFinite(risk) || risk <= 0 || risk > 1) {
    return { payload: null, error: "单笔风险比例需在 0~1 之间" };
  }
  const stop = Number(input.stopMultiplier);
  if (!Number.isFinite(stop) || stop <= 0) {
    return { payload: null, error: "止损倍数必须大于 0" };
  }

  const paramError = validateScanParams(input.params);
  if (paramError) return { payload: null, error: paramError };

  const { grid, error: gridError } = buildScanGrid(input.gridRows);
  if (gridError) return { payload: null, error: gridError };

  const gridValueError = validateScanGridValues(grid, input.params);
  if (gridValueError) return { payload: null, error: gridValueError };

  const dateError = validateDateRange(input.startDate, input.endDate);
  if (dateError) return { payload: null, error: dateError };

  const params: Record<string, number> = {};
  for (const field of BUILTIN_SCAN_PARAM_FIELDS) {
    params[field.key] = input.params[field.key] as number;
  }

  return {
    payload: {
      symbols: input.symbols,
      interval: input.signalInterval,
      params,
      initial_capital: input.capital,
      risk_per_trade_pct: input.riskPct,
      stop_multiplier: input.stopMultiplier,
      start_date: input.startDate || null,
      end_date: input.endDate || null,
      grid,
    },
    error: null,
  };
}
