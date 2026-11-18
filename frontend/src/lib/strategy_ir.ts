/** B8-D 策略向导草稿 → STRATEGY_PLAN v1 / Strategy IR v1（纯函数）。
 *
 *  职责：把向导里的「阶段链 + 条件树 + 执行周期」翻译成后端契约，并做**前端
 *  可判定**的必填/上限校验。语义校验（三值逻辑、状态机求值、数据覆盖）一律
 *  以后端 `/plan/validate`、`/ir/validate` 为准，本文件不实现求值。
 *
 *  关键约束（与 `docs/features/strategy-ir-and-runtime.md` 对齐）：
 *  - 阶段链是用户可见 phase 链，不是画布；单阶段 = 无状态机的纯触发规则，
 *    多阶段 = 一条规则内的线性状态机（FLAT → 阶段 2 → … → FLAT）；
 *  - IR 规则 `timeframes` 必须精确等于条件/状态机/动作引用周期的并集，
 *    顶层 `timeframes.evaluation` 必须等于所有规则并集；
 *  - 执行只允许 `next_open`，不生成 TTL/等待根数字段；
 *  - 执行周期 ≤ 最短评估周期，且必须属于 {1m,3m,5m,15m}；
 *  - 所有 JSON Pointer 只在后端错误里出现；前端文案全部中文。
 */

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

const PRESET_DESCRIPTION: Record<PresetKind, string> = {
  single: "一个评估周期内完成条件判断与开仓，适合简单突破/均线策略。",
  direction: "高周期判断方向，低周期等待触发；两个周期条件同时满足才开仓。",
  multi: "观察 → 建仓 → 离场三阶段线性链，每个阶段独立条件与动作。",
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

const MAX_CONDITION_DEPTH = 4; // 根组 + 3 层子组（含 NOT 包裹）
export const MAX_CONDITION_LEAVES = 24;
export const MAX_STAGES = 6;
const MIN_MULTI_STAGES = 3;
const RULE_ID_RE = /^[a-z][a-z0-9_]{1,63}$/;

let _idSeq = 0;
function _nextId(prefix: string): string {
  _idSeq += 1;
  return `${prefix}-${_idSeq}`;
}

function _isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function _num(value: unknown, fallback: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function _int(value: unknown, fallback: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.trunc(parsed) : fallback;
}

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

/* ---------------- 条件树草稿 ---------------- */

export interface OperandDraft {
  kind: OperandKind;
  tf: string;
  field: string;
  name: string;
  params: Record<string, number | string>;
  value: string;
  offset: number;
  positionField: string;
}

export interface ConditionNode {
  id: string;
  kind: "group" | "cmp";
  /** 组或单条件前的「非」；映射为 IR 的 NOT 包裹。 */
  negate: boolean;
  op: "AND" | "OR";
  children: ConditionNode[];
  left: OperandDraft;
  cmp: CmpOp;
  right: OperandDraft;
}

export function defaultIndicatorParams(name: string): Record<string, number | string> {
  return { ...(DEFAULT_INDICATOR_PARAMS[name] ?? { period: 20 }) };
}

/** 单个指标参数默认值；编辑框与预览/IR 共用，避免「预览 MA20、输入框 0」不一致。 */
export function indicatorParamDefault(name: string, key: string): number | string {
  const defaults = DEFAULT_INDICATOR_PARAMS[name] ?? { period: 20 };
  return defaults[key] ?? (key === "band" ? "middle" : 1);
}

export function makeOperand(partial: Partial<OperandDraft> = {}): OperandDraft {
  return {
    kind: "BAR_FIELD",
    tf: "15m",
    field: "close",
    name: "sma",
    params: defaultIndicatorParams("sma"),
    value: "0",
    offset: 0,
    positionField: "quantity",
    ...partial,
  };
}

export function makeBarOperand(tf: string, field = "close"): OperandDraft {
  return makeOperand({ kind: "BAR_FIELD", tf, field });
}

export function makeIndicatorOperand(tf: string, name = "sma"): OperandDraft {
  return makeOperand({ kind: "INDICATOR", tf, name, params: defaultIndicatorParams(name) });
}

export function makeGroup(op: "AND" | "OR" = "AND", children: ConditionNode[] = []): ConditionNode {
  return {
    id: _nextId("group"),
    kind: "group",
    negate: false,
    op,
    children,
    left: makeBarOperand("15m"),
    cmp: "GT",
    right: makeBarOperand("15m"),
  };
}

export function makeCmp(
  left: OperandDraft = makeBarOperand("15m"),
  cmp: CmpOp = "GT",
  right: OperandDraft = makeIndicatorOperand("15m"),
): ConditionNode {
  return {
    id: _nextId("cmp"),
    kind: "cmp",
    negate: false,
    op: "AND",
    children: [],
    left,
    cmp,
    right,
  };
}

export function cloneCondition(node: ConditionNode): ConditionNode {
  return {
    ...node,
    left: { ...node.left, params: { ...node.left.params } },
    right: { ...node.right, params: { ...node.right.params } },
    children: node.children.map(cloneCondition),
  };
}

/**
 * 条件树根统一为 AND 组。
 *
 * 单周期预设/历史 IR 可能以单个 CMP 作为根；编辑器只对组渲染组头与子树，
 * 根 CMP 会被降级成只读而无法编辑。统一包一层 AND 组（语义等价），
 * 让单条件与多条件都走同一套可编辑行。
 */
export function ensureGroupRoot(node: ConditionNode): ConditionNode {
  if (node.kind === "group") return node;
  return makeGroup("AND", [node]);
}

/** 把条件树中引用指定周期的操作数改到新周期（向导 context/trigger 变更时同步预设条件）。 */
export function retargetConditionTf(
  node: ConditionNode,
  from: string,
  to: string,
): ConditionNode {
  if (!from || !to || from === to) return node;
  if (node.kind === "cmp") {
    const left =
      (node.left.kind === "BAR_FIELD" || node.left.kind === "INDICATOR") &&
      node.left.tf === from
        ? { ...node.left, tf: to }
        : node.left;
    const right =
      (node.right.kind === "BAR_FIELD" || node.right.kind === "INDICATOR") &&
      node.right.tf === from
        ? { ...node.right, tf: to }
        : node.right;
    if (left === node.left && right === node.right) return node;
    return { ...node, left, right };
  }
  let changed = false;
  const children = node.children.map((child) => {
    const next = retargetConditionTf(child, from, to);
    if (next !== child) changed = true;
    return next;
  });
  return changed ? { ...node, children } : node;
}

const CLOSE_ACTIONS_SET: StageAction[] = ["CLOSE_LONG", "CLOSE_SHORT", "CLOSE"];
const OPEN_ACTIONS_SET: StageAction[] = ["OPEN_LONG", "OPEN_SHORT"];

/**
 * 阶段动作与位置联动（添加/移动/删除后校正）。
 *
 * - 单阶段不能只有平仓：平仓动作回退为开多；
 * - 多阶段第 1 段固定观察；中间段不能平仓（回退观察）；末段不能开仓（按方向转为平仓）。
 */
export function normalizeStageActions(stages: StageDraft[], multi: boolean): StageDraft[] {
  if (!stages.length) return stages;
  if (!multi) {
    return stages.map((stage) =>
      CLOSE_ACTIONS_SET.includes(stage.action) ? { ...stage, action: "OPEN_LONG" } : stage,
    );
  }
  const lastIndex = stages.length - 1;
  return stages.map((stage, index) => {
    if (index === 0) {
      return stage.action === "WATCH" ? stage : { ...stage, action: "WATCH" };
    }
    if (index === lastIndex) {
      if (!OPEN_ACTIONS_SET.includes(stage.action)) return stage;
      return {
        ...stage,
        action: stage.action === "OPEN_SHORT" ? "CLOSE_SHORT" : "CLOSE_LONG",
      };
    }
    return CLOSE_ACTIONS_SET.includes(stage.action) ? { ...stage, action: "WATCH" } : stage;
  });
}

/** 指标展示名：MA20 / MACD(12,26,9) / BOLL中轨(20,2)。 */
export function indicatorLabel(name: string, params: Record<string, number | string>): string {
  if (name === "sma" || name === "ema") {
    const prefix = name === "sma" ? "MA" : "EMA";
    return `${prefix}${_int(params.period, 20)}`;
  }
  if (name === "rsi") return `RSI${_int(params.period, 14)}`;
  if (name === "atr") return `ATR${_int(params.period, 14)}`;
  if (name === "volume_ma") return `VMA${_int(params.period, 20)}`;
  if (name === "macd") {
    return `MACD(${_int(params.fast, 12)},${_int(params.slow, 26)},${_int(params.signal, 9)})`;
  }
  if (name === "boll") {
    const band = String(params.band ?? "middle");
    const bandLabel = band === "upper" ? "上轨" : band === "lower" ? "下轨" : "中轨";
    return `BOLL${bandLabel}(${_int(params.period, 20)},${_num(params.std, 2)})`;
  }
  return name;
}

export function operandText(operand: OperandDraft): string {
  if (operand.kind === "BAR_FIELD") {
    const field = BAR_FIELD_LABEL[operand.field] ?? operand.field;
    return operand.offset > 0 ? `${field}[前 ${operand.offset} 根]` : field;
  }
  if (operand.kind === "INDICATOR") {
    return indicatorLabel(operand.name, operand.params);
  }
  if (operand.kind === "CONST") return operand.value || "0";
  if (operand.kind === "PARAM") return `参数 ${operand.name || "未选择"}`;
  return POSITION_FIELD_LABEL[operand.positionField] ?? operand.positionField;
}

/** 自然语言预览；空组返回「空条件组」。 */
export function conditionText(node: ConditionNode): string {
  if (node.kind === "cmp") {
    const base = `${operandText(node.left)} ${CMP_LABEL[node.cmp]} ${operandText(node.right)}`;
    return node.negate ? `非（${base}）` : base;
  }
  if (node.children.length === 0) return "空条件组";
  const base =
    node.children.length === 1
      ? conditionText(node.children[0])
      : `${node.op === "AND" ? "满足全部" : "满足任一"}：${node.children
          .map(conditionText)
          .join("；")}`;
  return node.negate ? `非（${base}）` : base;
}

/** 结构深度：根组算 1 层；NOT 包裹算 1 层。 */
export function conditionDepth(node: ConditionNode): number {
  const negate = node.negate ? 1 : 0;
  if (node.kind === "cmp") return 1 + negate;
  const childDepth = node.children.length
    ? Math.max(...node.children.map(conditionDepth))
    : 0;
  return 1 + negate + childDepth;
}

export function conditionLeafCount(node: ConditionNode): number {
  if (node.kind === "cmp") return 1;
  return node.children.reduce((total, child) => total + conditionLeafCount(child), 0);
}

/** 找到第一个空 AND/OR 组；无则 null。 */
export function firstEmptyGroup(node: ConditionNode): ConditionNode | null {
  if (node.kind === "group" && node.children.length === 0) return node;
  for (const child of node.children) {
    const empty = firstEmptyGroup(child);
    if (empty) return empty;
  }
  return null;
}

/** 条件树引用到的周期（不含 CONST/PARAM/POSITION）。 */
export function collectConditionTimeframes(node: ConditionNode, out = new Set<string>()): Set<string> {
  if (node.kind === "cmp") {
    for (const operand of [node.left, node.right]) {
      if ((operand.kind === "BAR_FIELD" || operand.kind === "INDICATOR") && operand.tf) {
        out.add(operand.tf);
      }
    }
    return out;
  }
  for (const child of node.children) collectConditionTimeframes(child, out);
  return out;
}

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

export function operandToIr(operand: OperandDraft): IrOperand {
  if (operand.kind === "BAR_FIELD") {
    return {
      kind: "BAR_FIELD",
      field: operand.field,
      tf: operand.tf,
      offset: Math.max(0, _int(operand.offset, 0)),
    };
  }
  if (operand.kind === "INDICATOR") {
    const defaults = defaultIndicatorParams(operand.name);
    const params: Record<string, number | string> = { ...defaults, ...operand.params };
    // 后端要求指标参数为整数（boll.band 除外）；缺失参数按指标默认值补齐，
    // 与预览（MA20/RSI14…）保持一致，不能静默回退成 period=1。
    for (const key of Object.keys(params)) {
      if (key !== "band") params[key] = _int(params[key], _int(defaults[key], 1));
    }
    return {
      kind: "INDICATOR",
      name: operand.name,
      params,
      tf: operand.tf,
      offset: Math.max(0, _int(operand.offset, 0)),
    };
  }
  if (operand.kind === "CONST") return { kind: "CONST", value: operand.value || "0" };
  if (operand.kind === "PARAM") return { kind: "PARAM", name: operand.name };
  return { kind: "POSITION", field: operand.positionField, symbol: "self" };
}

/** 草稿 → IR 条件；空组返回 null（由校验阻断，不生成恒真条件）。 */
export function conditionToIr(node: ConditionNode): IrCondition | null {
  if (node.kind === "cmp") {
    const cmp: IrCondition = {
      op: "CMP",
      left: operandToIr(node.left),
      cmp: node.cmp,
      right: operandToIr(node.right),
    };
    return node.negate ? { op: "NOT", arg: cmp } : cmp;
  }
  if (node.children.length === 0) return null;
  const args = node.children
    .map(conditionToIr)
    .filter((item): item is IrCondition => item !== null);
  if (args.length === 0) return null;
  const base: IrCondition = args.length === 1 ? args[0] : { op: node.op, args };
  return node.negate ? { op: "NOT", arg: base } : base;
}

function _andConditions(a: ConditionNode, b: ConditionNode): ConditionNode {
  return makeGroup("AND", [cloneCondition(a), cloneCondition(b)]);
}

/* ---------------- 阶段链 ---------------- */

export interface StageDraft {
  id: string;
  name: string;
  action: StageAction;
  condition: ConditionNode;
  /** 冷却：执行周期 bar 数；0=不限制。 */
  cooldown: number;
}

export interface IrAction {
  type: string;
  [key: string]: unknown;
}

export function makeStage(
  name: string,
  action: StageAction,
  condition: ConditionNode,
  cooldown = 0,
): StageDraft {
  return { id: _nextId("stage"), name, action, condition, cooldown };
}

function _maCondition(tf: string, cmp: CmpOp = "GT"): ConditionNode {
  return makeCmp(makeBarOperand(tf), cmp, makeIndicatorOperand(tf, "sma"));
}

/** 预设默认阶段链；用户可在 Step 2 继续编辑。 */
export function presetStages(
  preset: PresetKind,
  trigger: string,
  context: string | null,
): StageDraft[] {
  if (preset === "single") {
    return [makeStage("交易", "OPEN_LONG", _maCondition(trigger, "CROSS_OVER"))];
  }
  if (preset === "direction") {
    const directionTf = context ?? "60m";
    const condition = makeGroup("AND", [
      _maCondition(directionTf, "GT"),
      _maCondition(trigger, "CROSS_OVER"),
    ]);
    return [makeStage("方向+触发", "OPEN_LONG", condition)];
  }
  return [
    makeStage("观察", "WATCH", _maCondition(trigger, "GT")),
    makeStage("建仓", "OPEN_LONG", _maCondition(trigger, "CROSS_OVER")),
    makeStage("离场", "CLOSE_LONG", _maCondition(trigger, "CROSS_UNDER")),
  ];
}

export function presetDescription(preset: PresetKind): string {
  return PRESET_DESCRIPTION[preset];
}

function _stageHasExitAction(action: StageAction): boolean {
  return action === "CLOSE_LONG" || action === "CLOSE_SHORT" || action === "CLOSE";
}

function _stageHasOpenAction(action: StageAction): boolean {
  return action === "OPEN_LONG" || action === "OPEN_SHORT";
}

/** 阶段动作 → IR 动作列表（含 set_phase，便于监控显示用户阶段）。 */
export function stageActions(stage: StageDraft, trigger: string): IrAction[] {
  const phase: IrAction = { type: "SET_PHASE", value: stage.name };
  if (stage.action === "WATCH") return [phase];
  if (stage.action === "OPEN_LONG" || stage.action === "OPEN_SHORT") {
    return [
      {
        type: "OPEN",
        direction: stage.action === "OPEN_LONG" ? "LONG" : "SHORT",
        lots: "risk",
        stop: { kind: "ATR", mult: 2, tf: trigger },
      },
      phase,
    ];
  }
  return [{ type: "CLOSE", scope: "rule" }, phase];
}

function _actionTimeframes(stage: StageDraft, trigger: string): string[] {
  // OPEN 默认 ATR 止损引用触发周期；trigger 已计入规则 timeframes。
  return _stageHasOpenAction(stage.action) ? [trigger] : [];
}

/* ---------------- PLAN / IR ---------------- */

export interface StrategyPlanRule {
  id: string;
  name: string;
  summary: string;
  execution: { timeframe: string; mode: "next_open" };
}

export interface StrategyPlan {
  schema_version: number;
  source: "form_generated" | "custom_code";
  universe: { mode: "symbols"; symbols: string[] };
  timeframes: { execution: string; evaluation: string[] };
  rules: StrategyPlanRule[];
}

export interface StrategyIr {
  schema_version: number;
  universe: { mode: "symbols"; symbols: string[] };
  timeframes: { execution: string; evaluation: string[] };
  rules: Record<string, unknown>[];
  position_policy: Record<string, unknown>;
}

export interface StrategyBuildInput {
  ruleName: string;
  universe: string[];
  trigger: string;
  context: string | null;
  execution: string;
  stages: StageDraft[];
}

export interface StrategyBuildResult {
  plan: StrategyPlan;
  ir: StrategyIr;
  ruleTimeframes: string[];
}

export const DEFAULT_POSITION_POLICY: Record<string, unknown> = {
  ownership: "open_rule",
  reverse: false,
  stack: false,
  adopt_external: false,
  max_open_per_symbol: 1,
};

function _planSummary(input: StrategyBuildInput): string {
  const chain = input.stages.map((stage) => stage.name).join(" → ");
  return `${chain}；${input.trigger} 评估，${input.execution} 下一根开盘执行`;
}

/** 规则 timeframes：所有阶段条件/状态转移/动作引用周期的并集。 */
export function ruleTimeframes(stages: StageDraft[], trigger: string): string[] {
  const set = new Set<string>([trigger]);
  for (const stage of stages) {
    collectConditionTimeframes(stage.condition, set);
    for (const tf of _actionTimeframes(stage, trigger)) set.add(tf);
  }
  return sortTimeframes(set);
}

/** 单阶段：纯触发规则（无状态机）。 */
function _singleStageRule(stage: StageDraft, trigger: string, timeframes: string[]): Record<string, unknown> {
  const conditions = conditionToIr(stage.condition);
  return {
    id: "main",
    enabled: true,
    symbols: null,
    timeframes,
    evaluate_on: [trigger],
    conditions: conditions ?? { op: "AND", args: [] },
    actions: stageActions(stage, trigger),
    execution: { mode: "next_open" },
    cooldown: {
      after_open_bars: Math.max(0, _int(stage.cooldown, 0)),
      after_close_bars: 0,
      scope: "entry",
    },
    params: {},
  };
}

function _positionFlatCondition(): IrCondition {
  return {
    op: "CMP",
    left: { kind: "POSITION", field: "quantity", symbol: "self" },
    cmp: "LTE",
    right: { kind: "CONST", value: "0" },
  };
}

/** 多阶段：一条规则内的线性状态机（FLAT → stage_2 → … → FLAT）。 */
function _multiStageRule(
  stages: StageDraft[],
  trigger: string,
  timeframes: string[],
): Record<string, unknown> {
  const states: Record<string, unknown> = {};
  const first = stages[0];
  const second = stages[1];

  // 阶段 1 是观察/FLAT：阶段 2 的进入条件 = 阶段 1 条件 AND 阶段 2 条件。
  const entryCondition = _andConditions(first.condition, second.condition);
  states.FLAT = {
    on: [
      {
        to: "stage_2",
        when: conditionToIr(entryCondition),
        actions: stageActions(second, trigger),
      },
    ],
  };
  for (let index = 1; index < stages.length - 1; index += 1) {
    const next = stages[index + 1];
    states[`stage_${index + 1}`] = {
      on: [
        {
          to: `stage_${index + 2}`,
          when: conditionToIr(next.condition),
          actions: stageActions(next, trigger),
        },
      ],
    };
  }
  const lastIndex = stages.length - 1;
  states[`stage_${lastIndex + 1}`] = {
    on: [
      {
        to: "FLAT",
        when: _positionFlatCondition(),
        actions: [{ type: "SET_PHASE", value: first.name }],
      },
    ],
  };

  return {
    id: "main",
    enabled: true,
    symbols: null,
    timeframes,
    evaluate_on: [trigger],
    conditions: conditionToIr(first.condition) ?? { op: "AND", args: [] },
    state_machine: { initial: "FLAT", states },
    actions: [],
    execution: { mode: "next_open" },
    cooldown: {
      after_open_bars: Math.max(0, ...stages.map((stage) => _int(stage.cooldown, 0))),
      after_close_bars: 0,
      scope: "entry",
    },
    params: {},
  };
}

/** 向导草稿 → PLAN + IR（不做失败抛出；无效草稿由 validateStrategyDraft 阻断）。 */
export function buildStrategyDraft(input: StrategyBuildInput): StrategyBuildResult {
  const timeframes = ruleTimeframes(input.stages, input.trigger);
  const rule =
    input.stages.length <= 1
      ? _singleStageRule(input.stages[0] ?? makeStage("交易", "WATCH", makeGroup()), input.trigger, timeframes)
      : _multiStageRule(input.stages, input.trigger, timeframes);
  const plan: StrategyPlan = {
    schema_version: 1,
    source: "form_generated",
    universe: { mode: "symbols", symbols: [...input.universe] },
    timeframes: { execution: input.execution, evaluation: timeframes },
    rules: [
      {
        id: "main",
        name: input.ruleName,
        summary: _planSummary(input),
        execution: { timeframe: input.execution, mode: "next_open" },
      },
    ],
  };
  const ir: StrategyIr = {
    schema_version: 1,
    universe: { mode: "symbols", symbols: [...input.universe] },
    timeframes: { execution: input.execution, evaluation: timeframes },
    rules: [rule],
    position_policy: { ...DEFAULT_POSITION_POLICY },
  };
  return { plan, ir, ruleTimeframes: timeframes };
}

/** 可读链路（向导 Step 3 / 详情兜底）：阶段 1 → 阶段 2 → … → 执行周期下一根开盘。 */
export function strategyChain(input: StrategyBuildInput): string[] {
  const stages = input.stages.map(
    (stage) => `${stage.name}（${STAGE_ACTION_LABEL[stage.action]}）`,
  );
  return [...stages, `${TIMEFRAME_LABEL[input.execution as Timeframe] ?? input.execution} 下一根开盘执行`];
}

/* ---------------- 校验 ---------------- */

export interface DraftIssue {
  /** 1 类型与品种 / 2 规则与阶段 / 3 参数与确认。 */
  step: 1 | 2 | 3;
  message: string;
  /** 就近字段定位（UI 用，不提交后端）。 */
  field?: string;
}

export interface StrategyNameInput {
  name: string;
  universe: string[];
}

export function validateBasics(input: StrategyNameInput): DraftIssue[] {
  const issues: DraftIssue[] = [];
  const name = input.name.trim();
  if (!name) issues.push({ step: 1, field: "name", message: "请填写策略名称" });
  if (name.length > 40) {
    issues.push({ step: 1, field: "name", message: "策略名称不能超过 40 个字" });
  }
  if (input.universe.length === 0) {
    issues.push({ step: 1, field: "universe", message: "请至少选择一个品种" });
  }
  return issues;
}

function _conditionIssues(stage: StageDraft, index: number): DraftIssue[] {
  const issues: DraftIssue[] = [];
  const label = `阶段 ${index + 1}「${stage.name || "未命名"}」`;
  if (firstEmptyGroup(stage.condition)) {
    issues.push({ step: 2, field: `stage-${stage.id}`, message: `${label}：条件组不能为空` });
  }
  const leaves = conditionLeafCount(stage.condition);
  if (leaves === 0) {
    issues.push({ step: 2, field: `stage-${stage.id}`, message: `${label}：至少需要一个条件` });
  }
  if (leaves > MAX_CONDITION_LEAVES) {
    issues.push({
      step: 2,
      field: `stage-${stage.id}`,
      message: `${label}：条件总数不能超过 ${MAX_CONDITION_LEAVES} 个`,
    });
  }
  if (conditionDepth(stage.condition) > MAX_CONDITION_DEPTH) {
    issues.push({
      step: 2,
      field: `stage-${stage.id}`,
      message: `${label}：条件树最多 3 层子组`,
    });
  }
  return issues;
}

/** 常用策略向导校验（返回全部可定位问题，不只第一条）。 */
export function validateStrategyDraft(input: StrategyBuildInput, strategyName = ""): DraftIssue[] {
  const issues = strategyName ? validateBasics({ name: strategyName, universe: input.universe }) : [];
  if (!input.ruleName.trim()) {
    issues.push({ step: 2, field: "ruleName", message: "请填写规则名" });
  } else if (input.ruleName.trim().length > 40) {
    issues.push({ step: 2, field: "ruleName", message: "规则名不能超过 40 个字" });
  }
  if (!input.stages.length) {
    issues.push({ step: 2, field: "stages", message: "至少需要一个阶段" });
    return issues;
  }
  if (input.stages.length > MAX_STAGES) {
    issues.push({ step: 2, field: "stages", message: `阶段不能超过 ${MAX_STAGES} 个` });
  }
  if (!input.trigger) {
    issues.push({ step: 2, field: "trigger", message: "请选择触发周期" });
  } else if (!isTimeframe(input.trigger)) {
    issues.push({ step: 2, field: "trigger", message: "触发周期不受支持" });
  }
  if (!input.execution) {
    issues.push({ step: 2, field: "execution", message: "请选择执行周期" });
  } else if (!isExecutionTimeframe(input.execution)) {
    issues.push({ step: 2, field: "execution", message: "执行周期只支持 1m/3m/5m/15m" });
  }
  if (input.context && !isTimeframe(input.context)) {
    issues.push({ step: 2, field: "context", message: "context 周期不受支持" });
  }

  const names = new Set<string>();
  input.stages.forEach((stage, index) => {
    const name = stage.name.trim();
    if (!name) {
      issues.push({ step: 2, field: `stage-${stage.id}`, message: `阶段 ${index + 1}：请填写阶段名` });
    } else if (name.length > 20) {
      issues.push({ step: 2, field: `stage-${stage.id}`, message: `阶段 ${index + 1}：阶段名不能超过 20 个字` });
    } else if (names.has(name)) {
      issues.push({ step: 2, field: `stage-${stage.id}`, message: `阶段名「${name}」重复` });
    }
    names.add(name);
    issues.push(..._conditionIssues(stage, index));
    if (stage.cooldown < 0) {
      issues.push({
        step: 2,
        field: `stage-${stage.id}`,
        message: `阶段 ${index + 1}：冷却不能为负`,
      });
    }
  });

  if (input.stages.length > 1) {
    if (input.stages.length < MIN_MULTI_STAGES) {
      issues.push({
        step: 2,
        field: "stages",
        message: `多阶段策略至少需要 ${MIN_MULTI_STAGES} 个阶段（观察 → 建仓 → 离场）`,
      });
    }
    if (input.stages[0].action !== "WATCH") {
      issues.push({
        step: 2,
        field: `stage-${input.stages[0].id}`,
        message: "多阶段的第 1 个阶段必须为观察",
      });
    }
    for (let index = 1; index < input.stages.length - 1; index += 1) {
      if (_stageHasExitAction(input.stages[index].action)) {
        issues.push({
          step: 2,
          field: `stage-${input.stages[index].id}`,
          message: `阶段 ${index + 1}「${input.stages[index].name}」是中间阶段，不能平仓`,
        });
      }
    }
    const last = input.stages[input.stages.length - 1];
    if (_stageHasOpenAction(last.action)) {
      issues.push({
        step: 2,
        field: `stage-${last.id}`,
        message: `末阶段「${last.name}」不能开仓`,
      });
    }
  } else if (input.stages[0].action === "WATCH") {
    // 单阶段观察可保存（只更新阶段），不需要额外提示。
  } else if (_stageHasExitAction(input.stages[0].action)) {
    issues.push({
      step: 2,
      field: `stage-${input.stages[0].id}`,
      message: "单阶段策略不能只有平仓动作，请改为开仓或观察",
    });
  }

  if (isTimeframe(input.trigger)) {
    const tfs = ruleTimeframes(input.stages, input.trigger);
    const shortest = tfs.reduce(
      (min, tf) => Math.min(min, TIMEFRAME_MINUTES[tf as Timeframe] ?? 99999),
      99999,
    );
    if (isExecutionTimeframe(input.execution) && TIMEFRAME_MINUTES[input.execution] > shortest) {
      issues.push({
        step: 2,
        field: "execution",
        message: `执行周期不能大于最短评估周期（当前最短 ${tfs.join(" / ")}）`,
      });
    }
  }

  return issues;
}

/* ---------------- 自定义代码 PLAN ---------------- */

export interface CustomPlanRuleDraft {
  id: string;
  name: string;
  summary: string;
  /** 代码入口类名；与 PLAN 规则 id 一一对应。 */
  entrypoint: string;
}

export interface CustomDraftInput {
  universe: string[];
  execution: string;
  evaluation: string[];
  rules: CustomPlanRuleDraft[];
}

export function makeCustomRule(index: number): CustomPlanRuleDraft {
  return {
    id: `rule_${index + 1}`,
    name: `规则 ${index + 1}`,
    summary: "说明该规则的信号与执行逻辑",
    entrypoint: `Rule${index + 1}`,
  };
}

export function buildCustomPlan(input: CustomDraftInput): StrategyPlan {
  return {
    schema_version: 1,
    source: "custom_code",
    universe: { mode: "symbols", symbols: [...input.universe] },
    timeframes: { execution: input.execution, evaluation: sortTimeframes(input.evaluation) },
    rules: input.rules.map((rule) => ({
      id: rule.id.trim(),
      name: rule.name.trim(),
      summary: rule.summary.trim(),
      execution: { timeframe: input.execution, mode: "next_open" },
    })),
  };
}

export function buildEntrypoints(rules: CustomPlanRuleDraft[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const rule of rules) out[rule.id.trim()] = rule.entrypoint.trim();
  return out;
}

export function validateCustomDraft(input: CustomDraftInput, name: string): DraftIssue[] {
  const issues = validateBasics({ name, universe: input.universe });
  if (!input.evaluation.length) {
    issues.push({ step: 2, field: "evaluation", message: "请至少选择一个评估周期" });
  } else if (input.evaluation.some((tf) => !isTimeframe(tf))) {
    issues.push({ step: 2, field: "evaluation", message: "评估周期包含不支持的周期" });
  }
  if (!isExecutionTimeframe(input.execution)) {
    issues.push({ step: 2, field: "execution", message: "执行周期只支持 1m/3m/5m/15m" });
  } else if (input.evaluation.length) {
    const shortest = Math.min(
      ...input.evaluation.map(
        (tf) => TIMEFRAME_MINUTES[tf as Timeframe] ?? Number.POSITIVE_INFINITY,
      ),
    );
    if (TIMEFRAME_MINUTES[input.execution] > shortest) {
      issues.push({ step: 2, field: "execution", message: "执行周期不能大于最短评估周期" });
    }
  }
  if (input.rules.length === 0) {
    issues.push({ step: 2, field: "rules", message: "自定义策略至少需要一条 PLAN 规则" });
  }
  const ids = new Set<string>();
  input.rules.forEach((rule, index) => {
    const label = `规则 ${index + 1}`;
    const id = rule.id.trim();
    if (ids.has(id)) {
      issues.push({ step: 2, field: `rule-${index}`, message: `${label}：规则 id「${id}」重复` });
    } else if (!RULE_ID_RE.test(id)) {
      issues.push({
        step: 2,
        field: `rule-${index}`,
        message: `${label}：规则 id 需以小写字母开头，仅含小写字母、数字、下划线，2–64 位`,
      });
    }
    ids.add(id);
    if (!rule.name.trim()) {
      issues.push({ step: 2, field: `rule-${index}`, message: `${label}：请填写规则名称` });
    }
    if (!rule.summary.trim()) {
      issues.push({ step: 2, field: `rule-${index}`, message: `${label}：请填写规则摘要` });
    }
    if (!rule.entrypoint.trim()) {
      issues.push({ step: 2, field: `rule-${index}`, message: `${label}：请填写代码入口类名` });
    }
  });
  return issues;
}

/* ---------------- 后端 IR → 只读展示 ---------------- */

export interface IrDisplayAction {
  type: string;
  text: string;
}

export interface IrDisplayTransition {
  state: string;
  to: string;
  when: string;
  actions: IrDisplayAction[];
}

/** 后端规范化 IR → 条件树自然语言（只读；不用于执行）。 */
export function irConditionText(value: unknown): string {
  if (!_isPlainObject(value)) return "未声明条件";
  const op = String(value.op ?? "");
  if (op === "AND" || op === "OR") {
    const args = Array.isArray(value.args) ? value.args : [];
    if (!args.length) return "空条件组";
    if (args.length === 1) return irConditionText(args[0]);
    return `${op === "AND" ? "满足全部" : "满足任一"}：${args
      .map(irConditionText)
      .join("；")}`;
  }
  if (op === "NOT") return `非（${irConditionText(value.arg)}）`;
  if (op === "CMP") {
    return `${irOperandText(value.left)} ${CMP_LABEL[String(value.cmp) as CmpOp] ?? String(value.cmp)} ${irOperandText(value.right)}`;
  }
  return "未声明条件";
}

export function irOperandText(value: unknown): string {
  if (!_isPlainObject(value)) return "—";
  const kind = String(value.kind ?? "");
  if (kind === "BAR_FIELD") {
    return BAR_FIELD_LABEL[String(value.field)] ?? String(value.field ?? "—");
  }
  if (kind === "INDICATOR") {
    const params = _isPlainObject(value.params) ? value.params : {};
    return indicatorLabel(String(value.name), params as Record<string, number | string>);
  }
  if (kind === "CONST") return String(value.value ?? "0");
  if (kind === "PARAM") return `参数 ${String(value.name ?? "")}`;
  if (kind === "POSITION") {
    return POSITION_FIELD_LABEL[String(value.field)] ?? String(value.field ?? "—");
  }
  if (kind === "VOLUME_RATIO") return `量比(${String(value.period ?? "")})`;
  return "—";
}

/** OPEN 动作手数文案：`risk` → 按风险；正整数 → N 手。
 *  摘要接口只给动作类型（无 lots），不能把缺失值渲染成「undefined 手」。 */
function _lotsText(lots: unknown): string | null {
  if (lots === "risk") return "按风险";
  if (typeof lots === "number" && Number.isInteger(lots) && lots > 0) return `${lots} 手`;
  if (typeof lots === "string") {
    const value = Number(lots.trim());
    if (lots.trim() !== "" && Number.isInteger(value) && value > 0) return `${value} 手`;
  }
  return null;
}

export function irActionText(value: unknown): IrDisplayAction {
  if (!_isPlainObject(value)) return { type: "", text: "—" };
  const type = String(value.type ?? "");
  if (type === "OPEN") {
    const direction = value.direction === "SHORT" ? "空" : "多";
    const lots = _lotsText(value.lots);
    return { type, text: lots ? `开${direction}（${lots}）` : `开${direction}` };
  }
  if (type === "CLOSE") return { type, text: "平仓（本规则）" };
  if (type === "CANCEL") return { type, text: "撤单（本规则）" };
  if (type === "SET_PHASE") return { type, text: `阶段设为「${String(value.value ?? "")}」` };
  if (type === "SET_REASON") return { type, text: `原因设为「${String(value.value ?? "")}」` };
  if (type === "NOOP") return { type, text: "观察（不交易）" };
  return { type, text: type || "—" };
}

/** 规则的全部动作对象（顶层 actions + 状态机各转移 actions），按声明顺序。
 *  规则摘要接口只给动作类型；需要 lots 等细节时回查完整 IR。 */
export function irRuleActions(rule: unknown): Record<string, unknown>[] {
  if (!_isPlainObject(rule)) return [];
  const actions: Record<string, unknown>[] = [];
  const push = (value: unknown): void => {
    if (!Array.isArray(value)) return;
    for (const item of value) {
      if (_isPlainObject(item)) actions.push(item);
    }
  };
  push(rule.actions);
  const machine = rule.state_machine;
  if (_isPlainObject(machine) && _isPlainObject(machine.states)) {
    for (const state of Object.values(machine.states)) {
      if (!_isPlainObject(state) || !Array.isArray(state.on)) continue;
      // ❌ 不能把 state.on 数组里的转移对象（{to, when, actions}）当动作收集；
      //    只有转移自身的 actions 才是动作。
      for (const transition of state.on) {
        if (_isPlainObject(transition)) push(transition.actions);
      }
    }
  }
  return actions;
}

/** 摘要动作类型 → 文案：同类型优先用完整 IR 动作补齐 lots 等细节，
 *  完整动作缺失时安全降级（如只显示「开多」，不输出 undefined）。 */
export function irActionLabels(rule: unknown, types: string[]): string[] {
  const byType = new Map<string, Record<string, unknown>>();
  for (const action of irRuleActions(rule)) {
    const type = String(action.type ?? "");
    if (type && !byType.has(type)) byType.set(type, action);
  }
  return types.map((type) => irActionText(byType.get(type) ?? { type }).text);
}

/** 状态机 → 状态 × 转移表格（无画布）。 */
export function irStateTransitions(rule: unknown): IrDisplayTransition[] {
  if (!_isPlainObject(rule)) return [];
  const machine = rule.state_machine;
  if (!_isPlainObject(machine)) return [];
  const states = _isPlainObject(machine.states) ? machine.states : {};
  const rows: IrDisplayTransition[] = [];
  for (const [state, raw] of Object.entries(states)) {
    const transitions = _isPlainObject(raw) && Array.isArray(raw.on) ? raw.on : [];
    if (!transitions.length) {
      rows.push({ state, to: "—", when: "无转移", actions: [] });
      continue;
    }
    for (const transition of transitions) {
      if (!_isPlainObject(transition)) continue;
      const actions = Array.isArray(transition.actions)
        ? transition.actions.map(irActionText)
        : [];
      rows.push({
        state,
        to: String(transition.to ?? "—"),
        when: irConditionText(transition.when),
        actions,
      });
    }
  }
  return rows;
}

/** 规则冷却文案：0=不限制。 */
export function cooldownText(cooldown: unknown): string {
  if (!_isPlainObject(cooldown)) return "未声明";
  const open = _int(cooldown.after_open_bars, 0);
  const close = _int(cooldown.after_close_bars, 0);
  if (open === 0 && close === 0) return "不限制";
  const scope = String(cooldown.scope ?? "entry");
  const scopeLabel = scope === "all" ? "全部" : scope === "exit" ? "平仓" : "开仓";
  return `开仓后 ${open} 根 / 平仓后 ${close} 根（${scopeLabel}）`;
}

/** 自定义代码提示：阶段/原因未声明时不伪造。 */
export function planSourceText(source: string | null | undefined): string {
  if (source === "custom_code") return "自定义代码（阶段/原因由代码声明）";
  if (source === "form_generated") return "表单生成";
  return "未声明";
}
