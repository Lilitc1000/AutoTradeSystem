/** 回测参数扫描表单（纯函数）。
 *
 *  契约（设计页 §D2/D3/D5/D6 + §17 A2c 增量）：
 *  - 扫描维度 = 多信号周期（1..4，多选）× 参数网格 × 单执行周期（真实参与成交）；
 *  - **慢执行合法**（`signal<execution`）：信号只登记 pending，等待下一根执行 bar，
 *    并在该 bar open 前用已收盘信号数据重确认；失效丢弃、不承诺立即成交；
 *    前端只提示、不阻断（不得再按旧的“执行周期不能慢于最短信号周期”拦截）；
 *  - 扫描对象是策略最新版本（`strategy_id + current_version`，IR 或 CODE），
 *    与历史回测任务绑定版本无关；LEGACY 不扫描；
 *  - 候选 = `signal_intervals × 参数组合`；候选总数上限 100，超限前端阻断；
 *  - 基础参数与网格字段由策略最新版本 `params_schema` 动态生成，只接受 int 参数，
 *    float/bool/string/enum 不进入扫描；禁止 JSON 文本域；
 *  - 扫描网格最多 2 个参数，值用逗号/空格分隔整数（0/负数是否合法取决于字段 min/max）；
 *  - 日期范围可选，显式发送 null 表示全部历史（与新建回测口径一致）。
 *
 *  本文件不依赖 Vue/DOM，可直接单测；扫描弹窗只负责收集字符串并调用这里。
 */

import { validateDateRange } from "../../lib/backtest_display";
import { buildParamFields } from "../../lib/paramsSchema";
import type { RollAdjustMode } from "../../api/backtest";
import type { StrategyKind } from "../../api/strategies";
import type { ScanPayload } from "./api";

/** 可扫描参数：schema 中 type=int 的字段，默认值优先取策略版本 params。 */
export interface ScanParamField {
  key: string;
  label: string;
  defaultValue: number;
  min: number | null;
  max: number | null;
}

export const MAX_SCAN_GRID_PARAMS = 2;
export const MAX_SCAN_GRID_VALUES = 20;
export const MAX_SCAN_SIGNAL_INTERVALS = 4;
export const MAX_SCAN_CANDIDATES = 100;

/** 扫描周期允许集合：与后端 `SUPPORTED_INTERVALS` 一致（执行/信号共用）。 */
export const SCAN_INTERVAL_OPTIONS: readonly { value: string; label: string; minutes: number }[] = [
  { value: "1m", label: "1 分钟", minutes: 1 },
  { value: "3m", label: "3 分钟", minutes: 3 },
  { value: "5m", label: "5 分钟", minutes: 5 },
  { value: "15m", label: "15 分钟", minutes: 15 },
  { value: "30m", label: "30 分钟", minutes: 30 },
  { value: "60m", label: "60 分钟", minutes: 60 },
  { value: "4h", label: "4 小时", minutes: 240 },
  { value: "day", label: "日线", minutes: 1440 },
];

const _INTERVAL_MINUTES = new Map(SCAN_INTERVAL_OPTIONS.map((item) => [item.value, item.minutes]));

/** B-5：换月复权口径（回测/扫描共用，唯一来源）。
 *  ratio 保收益率（后端默认）、difference 保点数、none 不复权。 */
export const DEFAULT_ROLL_ADJUST: RollAdjustMode = "ratio";

export interface RollAdjustOption {
  value: RollAdjustMode;
  label: string;
}

export const ROLL_ADJUST_OPTIONS: readonly RollAdjustOption[] = [
  { value: "ratio", label: "比例复权（保收益率）" },
  { value: "difference", label: "价差复权（保点数）" },
  { value: "none", label: "不复权" },
];

/** 表单三值校验：非法/缺失一律回落到 ratio，保证请求永远带合法口径。 */
export function normalizeRollAdjust(value: unknown): RollAdjustMode {
  const option = ROLL_ADJUST_OPTIONS.find((item) => item.value === value);
  return option?.value ?? DEFAULT_ROLL_ADJUST;
}

/** 复权口径 → 展示文案；空值/旧报告占位返回 null，未知码原样返回（不冒充 ratio）。 */
export function rollAdjustLabel(value: unknown): string | null {
  const mode = String(value ?? "").trim();
  if (!mode || mode === "-" || mode === "NOT_APPLICABLE") return null;
  return ROLL_ADJUST_OPTIONS.find((item) => item.value === mode)?.label ?? mode;
}

/** 复权不适用原因码 → 用户文案；未知码回退通用说明（不直出后端 reason）。 */
const ROLL_ADJUST_NOT_APPLICABLE_REASONS: Record<string, string> = {
  IR_ROLL_ADJUST_UNSUPPORTED: "IR 用户策略暂未接入后复权",
};

export function rollAdjustNotApplicableText(reason: unknown): string {
  const code = String(reason ?? "").trim();
  return ROLL_ADJUST_NOT_APPLICABLE_REASONS[code] ?? "当前策略类型不适用";
}

/** 周期 → 分钟数；未知周期返回 null（调用方必须按非法处理）。 */
export function intervalMinutes(interval: string): number | null {
  return _INTERVAL_MINUTES.get(interval) ?? null;
}

/** `interval_minutes` → 系统标准短标签；`<=0` 无法推导返回 null。 */
export function intervalLabelFromMinutes(minutes: number | null | undefined): string | null {
  if (minutes === null || minutes === undefined || minutes <= 0) return null;
  if (minutes === 1440) return "day";
  if (minutes === 240) return "4h";
  if (minutes === 60) return "60m";
  return `${minutes}m`;
}

/** 信号周期去重后按分钟升序（与后端规范化顺序一致，候选/请求都可复现）。 */
export function normalizeSignalIntervals(intervals: string[]): string[] {
  const unique = Array.from(new Set(intervals.filter(Boolean)));
  return unique.sort((a, b) => {
    const left = intervalMinutes(a) ?? Number.MAX_SAFE_INTEGER;
    const right = intervalMinutes(b) ?? Number.MAX_SAFE_INTEGER;
    return left - right;
  });
}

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

function _integer(value: unknown): number | null {
  const parsed = _number(value);
  return parsed !== null && Number.isInteger(parsed) ? parsed : null;
}

function _clamp(value: number, min: number | null, max: number | null): number {
  let next = value;
  if (min !== null && next < min) next = min;
  if (max !== null && next > max) next = max;
  return next;
}

/** 以策略最新版本的 `params` 为初值；缺失取 schema 默认值，再缺失给合理默认（2）。
 *  min/max 来自 schema，最终值会夹在区间内，保证表单提交前不因默认值非法被拦。 */
export function scanParamDefaults(
  fields: ScanParamField[],
  source: unknown,
): Record<string, number> {
  const raw = _isPlainObject(source) ? source : {};
  const out: Record<string, number> = {};
  for (const field of fields) {
    const fromParams = _integer(raw[field.key]);
    const fromSchema = _integer(field.defaultValue);
    out[field.key] = _clamp(fromParams ?? fromSchema ?? 2, field.min, field.max);
  }
  return out;
}

/** IR 默认网格值：按字段 min/max 生成最多 3 个合法整数。
 *  避免固定 5,10,20 在字段 max<20 时打开弹窗即触发超限；CODE 仍用固定默认。 */
export function scanDefaultGridValues(field: ScanParamField): number[] {
  const base = _clamp(field.defaultValue, field.min, field.max);
  const values: number[] = [];
  for (let offset = 0; offset < 3; offset += 1) {
    const value = _clamp(base + offset, field.min, field.max);
    if (!values.includes(value)) values.push(value);
  }
  return values;
}

/** 由策略版本 schema 生成可扫描字段：只保留 int，默认值优先取版本 params。
 *  float/bool/string/enum 一律不进入扫描（后端网格只接受整数）。 */
export function buildScanParamFields(  schema: Record<string, unknown> | null | undefined,
  baseParams: Record<string, unknown> | null | undefined,
): ScanParamField[] {
  const raw = baseParams ?? {};
  return buildParamFields(schema)
    .filter((field) => field.type === "int")
    .map((field) => {
      const fromParams = _integer(raw[field.key]);
      const fromSchema = _integer(field.defaultValue);
      return {
        key: field.key,
        label: field.label,
        defaultValue: _clamp(fromParams ?? fromSchema ?? 2, field.min, field.max),
        min: field.min,
        max: field.max,
      };
    });
}

/** 基础参数校验（整数、schema 下限/上限）；返回第一条中文错误。 */
export function validateScanParams(
  values: Record<string, number | null>,
  fields: ScanParamField[],
): string | null {
  for (const field of fields) {
    const value = values[field.key];
    if (value === null || value === undefined) return `请填写「${field.label}」`;
    if (!Number.isInteger(value)) return `「${field.label}」必须是整数`;
    if (field.min !== null && value < field.min) {
      return `「${field.label}」不能小于 ${field.min}`;
    }
    if (field.max !== null && value > field.max) {
      return `「${field.label}」不能大于 ${field.max}`;
    }
  }
  return null;
}

/** 值列表：逗号/中文逗号/顿号/空格分隔的整数（含 0/负数，合法性由字段 min/max 决定）；
 *  明确拒绝 JSON 文本。 */
export function parseScanValues(text: string): { values: number[]; error: string | null } {
  const raw = text.trim();
  if (!raw) return { values: [], error: "请至少填写一个值" };
  if (/[[\]{}"]/.test(raw)) {
    return { values: [], error: "不支持 JSON 文本；请用逗号分隔整数（如 -1, 0, 5）" };
  }
  const values: number[] = [];
  for (const token of raw.split(/[,，、\s]+/).filter(Boolean)) {
    const value = Number(token);
    if (!Number.isFinite(value) || !Number.isInteger(value)) {
      return { values: [], error: `「${token}」不是整数` };
    }
    if (!values.includes(value)) values.push(value);
  }
  if (values.length === 0) return { values: [], error: "请至少填写一个值" };
  if (values.length > MAX_SCAN_GRID_VALUES) {
    return { values: [], error: `单个参数最多 ${MAX_SCAN_GRID_VALUES} 个值（当前 ${values.length}）` };
  }
  return { values, error: null };
}

/** 结构化网格行 → 后端 grid；空行忽略，重复参数/非法值给出中文错误。 */
export function buildScanGrid(
  rows: ScanGridRow[],
  fields: ScanParamField[],
): {
  grid: Record<string, number[]>;
  error: string | null;
} {
  const grid: Record<string, number[]> = {};
  let count = 0;
  for (const row of rows) {
    const key = row.key.trim();
    const rawValues = row.values.trim();
    if (!key && !rawValues) continue;
    const field = fields.find((item) => item.key === key);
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

/** 网格取值校验：只按 schema 的 min/max 检查（min 可为 ≤0，允许 0/负数）；
 *  参数间业务约束由后端逐组合执行时判定。前端不写死参数名或参数规则，
 *  一切可扫描字段与边界都来自策略最新版本的 `params_schema`。 */
export function validateScanGridValues(
  grid: Record<string, number[]>,
  fields: ScanParamField[],
): string | null {
  for (const [key, values] of Object.entries(grid)) {
    const field = fields.find((item) => item.key === key);
    if (!field) return `不支持参数「${key}」`;
    for (const value of values) {
      if (!Number.isInteger(value)) {
        return `「${field.label}」扫描值必须是整数`;
      }
      if (field.min !== null && value < field.min) {
        return `「${field.label}」扫描值不能小于 ${field.min}（当前 ${value}）`;
      }
      if (field.max !== null && value > field.max) {
        return `「${field.label}」扫描值不能大于 ${field.max}（当前 ${value}）`;
      }
    }
  }
  return null;
}

/** 网格组合数（各扫描参数值数量的笛卡尔积）；无扫描参数返回 0。 */
export function scanGridCombinationCount(grid: Record<string, number[]>): number {
  const lists = Object.values(grid);
  if (lists.length === 0) return 0;
  return lists.reduce((total, values) => total * values.length, 1);
}

/** 宽松解析网格行：供候选预览实时展示，不因半填写的行中断；提交仍走严格校验。 */
export function parseScanGridLenient(
  rows: ScanGridRow[],
  fields: ScanParamField[],
): Record<string, number[]> {
  const grid: Record<string, number[]> = {};
  for (const row of rows) {
    const key = row.key.trim();
    if (!key || key in grid) continue;
    if (!fields.some((field) => field.key === key)) continue;
    const parsed = parseScanValues(row.values);
    if (!parsed.error) grid[key] = parsed.values;
  }
  return grid;
}

/** 信号/执行周期结构校验（不含候选上限，候选数依赖网格）。
 *
 *  注意：**不再校验执行周期快慢**。`signal<execution`（慢执行）由后端 A2c 的
 *  pending/重确认承接，前端只通过 `slowExecutionNotice` 提示，不阻断提交。
 *  IR 的评估周期来自 PLAN，不受 CODE 的「最多 4 个」限制；CODE 保持原上限。
 */
export function validateScanIntervals(
  signalIntervals: string[],
  executionInterval: string,
  strategyKind: StrategyKind | null = null,
): string | null {
  const signals = Array.from(new Set(signalIntervals.filter(Boolean)));
  if (signals.length === 0) return "请至少选择一个信号周期";
  if (strategyKind !== "IR" && signals.length > MAX_SCAN_SIGNAL_INTERVALS) {
    return `信号周期最多 ${MAX_SCAN_SIGNAL_INTERVALS} 个（当前 ${signals.length}）`;
  }
  const invalidSignal = signals.find((item) => intervalMinutes(item) === null);
  if (invalidSignal) return `信号周期「${invalidSignal}」不受支持`;
  if (!executionInterval) return "请选择执行周期";
  const execution = intervalMinutes(executionInterval);
  if (execution === null) return `执行周期「${executionInterval}」不受支持`;
  return null;
}

/** 是否存在慢执行候选（任一信号周期比执行周期更快）。 */
export function isSlowExecution(
  signalIntervals: string[],
  executionInterval: string,
): boolean {
  const execution = intervalMinutes(executionInterval);
  if (execution === null) return false;
  return signalIntervals.some((interval) => {
    const signal = intervalMinutes(interval);
    return signal !== null && signal < execution;
  });
}

/** 慢执行提示文案：说明等待、重确认、失效丢弃与“不承诺立即成交”。 */
export const SLOW_EXECUTION_NOTICE =
  "执行周期慢于部分信号周期：这些信号不会立即成交，而是等待下一根执行 bar，" +
  "并在该 bar 开盘（open）前用截至当时已收盘的信号数据重新确认；" +
  "重确认失效的信号会被丢弃，不排队、不重试，也不承诺立即成交。";

/** 慢执行提示；无需提示（执行周期不慢于任一信号周期）返回 null。 */
export function slowExecutionNotice(
  signalIntervals: string[],
  executionInterval: string,
): string | null {
  return isSlowExecution(signalIntervals, executionInterval) ? SLOW_EXECUTION_NOTICE : null;
}

/** 扫描响应 `pending_stats` 的中文标签（顺序即展示顺序）。
 *
 *  `filled` 与 `executed` 后端同值，只展示 `executed`；`cancelled`/`replaced` 是派生合计，
 *  标签注明“合计”，避免与分项重复时被误解为额外事件。
 *  标题刻意不用英文 pending：结果视图统一中文术语，避免中英混排。
 */
export const PENDING_STATS_TITLE = "慢执行待成交统计";

/** 结果视图 pending 口径说明（tooltip）：解释各字段关系，避免把“创建”误读为“已成交”。 */
export const PENDING_STATS_TOOLTIP =
  "创建 = 本次扫描生成的慢执行挂起单；等待中 = 尚未处理；" +
  "已成交、过期、重确认失效、同向覆盖、撤销、拒单等是创建后的去向；" +
  "取消合计、替换合计是派生合计，不与分项重复相加。";
export interface PendingStatField {
  key: string;
  label: string;
}

export const PENDING_STAT_FIELDS: readonly PendingStatField[] = [
  { key: "created", label: "创建" },
  { key: "pending", label: "等待中" },
  { key: "confirmed", label: "已确认" },
  { key: "executed", label: "已成交" },
  { key: "invalidated", label: "重确认失效" },
  { key: "expired", label: "过期" },
  { key: "superseded", label: "同向覆盖" },
  { key: "cancelled_reverse", label: "反向撤销" },
  { key: "cancelled_roll", label: "换月撤销" },
  { key: "risk_rejected", label: "风控拒绝" },
  { key: "rejected", label: "拒单" },
  { key: "skipped", label: "跳过" },
  { key: "cancelled", label: "取消合计" },
  { key: "replaced", label: "替换合计" },
];

export interface PendingStatEntry {
  key: string;
  label: string;
  value: number;
}

/** 解析 `pending_stats`；字段缺失/非对象/空对象返回 null（旧响应显示“未记录”，
 *  不得用 0 冒充后端真实统计）。只返回后端真实存在的数值字段。 */
export function pendingStatEntries(stats: unknown): PendingStatEntry[] | null {
  if (!_isPlainObject(stats)) return null;
  const entries: PendingStatEntry[] = [];
  for (const field of PENDING_STAT_FIELDS) {
    const value = stats[field.key];
    if (typeof value === "number" && Number.isFinite(value)) {
      entries.push({ key: field.key, label: field.label, value });
    }
  }
  return entries.length > 0 ? entries : null;
}

/** 结果视图用的 pending 行：保留全部 14 个字段，缺失值 `null`（渲染“不适用”并置灰）。
 *  与 `pendingStatEntries` 的分工：后者判断“是否记录”，本函数负责“逐项缺省展示”。
 */
export interface PendingStatRow extends PendingStatField {
  value: number | null;
}

export function pendingStatRows(stats: unknown): PendingStatRow[] | null {
  const entries = pendingStatEntries(stats);
  if (!entries) return null;
  const byKey = new Map(entries.map((entry) => [entry.key, entry.value]));
  return PENDING_STAT_FIELDS.map((field) => ({
    key: field.key,
    label: field.label,
    value: byKey.get(field.key) ?? null,
  }));
}


export interface CandidatePreview {
  count: number;
  labels: string[];
}

/** 候选组合预览：按规范化信号周期 + 参数组合生成前 `limit` 条。
 *  IR 无信号周期维度：候选数只算网格组合，展示周期取 PLAN 最短评估周期；
 *  CODE 保持「信号周期 × 参数组合」原口径。 */
export function buildCandidatePreview(
  signalIntervals: string[],
  gridRows: ScanGridRow[],
  params: Record<string, number | null>,
  fields: ScanParamField[],
  strategyKind: StrategyKind | null = null,
  limit = 8,
): CandidatePreview {
  const signals = normalizeSignalIntervals(signalIntervals);
  const grid = parseScanGridLenient(gridRows, fields);
  const keys = fields.map((field) => field.key).filter((key) => key in grid);
  // IR 的候选只随参数网格变化；周期仅用于展示（最短评估周期）。
  const displaySignals = strategyKind === "IR" ? signals.slice(0, 1) : signals;
  if (displaySignals.length === 0 || keys.length === 0) return { count: 0, labels: [] };

  const combos: Record<string, number>[] = [{}];
  for (const key of keys) {
    const values = grid[key] ?? [];
    const next: Record<string, number>[] = [];
    for (const combo of combos) {
      for (const value of values) next.push({ ...combo, [key]: value });
    }
    combos.splice(0, combos.length, ...next);
  }
  const count = displaySignals.length * combos.length;
  const labels: string[] = [];
  for (const signal of displaySignals) {
    for (const combo of combos) {
      if (labels.length >= limit) return { count, labels };
      const merged: Record<string, number | null> = { ...params, ...combo };
      const paramText = fields
        .map((field) => {
          const value = merged[field.key];
          return value === null || value === undefined ? null : `${field.key}=${value}`;
        })
        .filter((item): item is string => item !== null)
        .join(" ");
      labels.push(`${signal} · ${paramText}`);
    }
  }
  return { count, labels };
}

export interface ScanPayloadInput {
  symbols: string[];
  signalIntervals: string[];
  executionInterval: string;
  params: Record<string, number | null>;
  gridRows: ScanGridRow[];
  capital: string;
  riskPct: string;
  stopMultiplier: string;
  startDate: string | null;
  endDate: string | null;
  /** B-5 P2：复权口径；非法/缺失默认 ratio。IR 不适用复权，构建时强制 none。 */
  rollAdjust?: RollAdjustMode | string | null;
  /** 扫描对象：策略最新 IR/CODE 版本；IR 不适用复权。 */
  strategyId: string;
  strategyVersion: number;
  /** 最新版本类型；缺省按 CODE 处理（IR 强制 roll_adjust=none，且不发 strategy_kind）。 */
  strategyKind?: StrategyKind | null;
  /** 由最新版本 schema 生成的可扫描字段；为空时禁止提交。 */
  fields: ScanParamField[];
}

/** 组装 `/api/backtest/scan` 请求；返回 error 时调用方不得发起请求。 */
export function buildScanPayload(input: ScanPayloadInput): {
  payload: ScanPayload | null;
  error: string | null;
} {
  if (!input.strategyId) {
    return { payload: null, error: "缺少策略信息，请从当前策略回测任务进入扫描" };
  }
  if (!Number.isInteger(input.strategyVersion) || input.strategyVersion <= 0) {
    return { payload: null, error: "缺少有效的策略版本，无法发起扫描" };
  }
  if (input.fields.length === 0) {
    return { payload: null, error: "该策略没有可扫描的整数参数" };
  }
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

  const intervalError = validateScanIntervals(
    input.signalIntervals,
    input.executionInterval,
    input.strategyKind,
  );
  if (intervalError) return { payload: null, error: intervalError };

  const paramError = validateScanParams(input.params, input.fields);
  if (paramError) return { payload: null, error: paramError };

  const { grid, error: gridError } = buildScanGrid(input.gridRows, input.fields);
  if (gridError) return { payload: null, error: gridError };

  const gridValueError = validateScanGridValues(grid, input.fields);
  if (gridValueError) return { payload: null, error: gridValueError };

  const signals = normalizeSignalIntervals(input.signalIntervals);
  const gridCount = scanGridCombinationCount(grid);
  // IR 无信号周期维度：候选数只算网格组合；CODE 仍为信号周期 × 参数组合。
  const candidateCount = input.strategyKind === "IR" ? gridCount : signals.length * gridCount;
  if (candidateCount > MAX_SCAN_CANDIDATES) {
    const scope = input.strategyKind === "IR" ? "网格" : "信号周期或网格";
    return {
      payload: null,
      error: `候选数 ${candidateCount} 超过上限 ${MAX_SCAN_CANDIDATES}，请缩小${scope}`,
    };
  }

  const dateError = validateDateRange(input.startDate, input.endDate);
  if (dateError) return { payload: null, error: dateError };

  const params: Record<string, number> = {};
  for (const field of input.fields) {
    params[field.key] = input.params[field.key] as number;
  }

  return {
    payload: {
      symbols: input.symbols,
      signal_intervals: signals,
      execution_interval: input.executionInterval,
      params,
      initial_capital: input.capital,
      risk_per_trade_pct: input.riskPct,
      stop_multiplier: input.stopMultiplier,
      start_date: input.startDate || null,
      end_date: input.endDate || null,
      grid,
      // IR 不适用复权：前端固定 none（后端同样忽略并强制 none）；CODE 保留用户选择。
      roll_adjust: input.strategyKind === "IR" ? "none" : normalizeRollAdjust(input.rollAdjust),
      strategy_id: input.strategyId,
      strategy_version: input.strategyVersion,
    },
    error: null,
  };
}
