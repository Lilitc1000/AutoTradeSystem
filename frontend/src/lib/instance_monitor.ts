/** 实例监控展示（纯函数）：状态 → 品种/规则行、统计条、事件中文映射。
 *
 *  真相源约束：
 *  - 后端 `declared` 只给 `false` 条目；字段为 null 且 declared=false 时显示
 *    「未声明」，**不得**用 0/空串伪装；`0`/`false` 是正常值；
 *  - 行粒度 = 账号 + 品种 + 规则；多规则不得用一条全局阶段代表品种；
 *  - 信号时间 = trigger bar 闭合（`bar_close_ts`），成交时间 = 事件 `ts`，
 *    两者不混用；
 *  - 实时时间线最新在上；回测时间线最早在上（由调用方决定排序）。
 */

import type { InstanceStateResponse, StrategyInstance, StrategyStateEvent, SymbolState } from "../api/strategies";

export interface MonitorRow {
  key: string;
  accountId: number | null;
  symbol: string;
  ruleId: string;
  phase: string | null;
  phaseDeclared: boolean;
  machineState: string | null;
  machineStateDeclared: boolean;
  reason: string | null;
  reasonDeclared: boolean;
  positionText: string;
  hasPosition: boolean;
  dataGap: boolean;
  errorState: string;
  updatedAt: string | null;
  lastEventSeq: number;
  lastBarText: string;
  /** CTP-C：最近评估 bar 来源（ctp|tq|tq_fallback）；null = 后端未声明。 */
  barSource: string | null;
  barSourceDeclared: boolean;
  /** CTP-E：最近一根 bar 的来源/时间（规则级优先，品种级兜底）；后端旧响应为 null。 */
  lastBarSource: string | null;
  lastBarTs: string | null;
  /** CTP-E：bar 源暂停原因码（BAR_SOURCE_UNAVAILABLE）；无暂停为 null。 */
  barBlockedReason: string | null;
}

export interface MonitorStats {
  symbolCount: number;
  activeSymbols: number;
  abnormalSymbols: number;
  updatedAt: string | null;
  rowCount: number;
}

function _declared(symbolState: SymbolState, ruleId: string, field: string): boolean {
  return symbolState.declared?.[`${ruleId}.${field}`] !== false;
}

/** 内置状态机状态 → 中文；未知值不伪造含义，显示「未知（原值）」。 */
const MACHINE_STATE_LABELS: Record<string, string> = {
  FLAT: "空仓",
  IDLE: "空闲",
  ARMED: "待触发",
  IN_POSITION: "持仓",
};

export function machineStateLabel(value: string | null): string {
  if (value === null || value === "") return "未声明";
  const label = MACHINE_STATE_LABELS[value];
  if (label) return label;
  const stage = /^stage_(\d+)$/.exec(value);
  if (stage) return `阶段 ${stage[1]}`;
  return `未知（${value}）`;
}

function directionLabel(value: string | null | undefined): string {
  const key = String(value ?? "").toUpperCase();
  if (key === "LONG" || key === "BUY" || key === "多") return "多";
  if (key === "SHORT" || key === "SELL" || key === "空") return "空";
  return key || "—";
}

/** 持仓归属规则：优先 position.rule_id，缺失时回退 ownership.rule_id。 */
function positionRuleId(symbolState: SymbolState): string {
  return symbolState.position?.rule_id || symbolState.ownership?.rule_id || "";
}

/**
 * 持仓展示按规则归属：同一品种多规则时，只有归属规则行显示持仓，
 * 其他规则行显示空仓，避免把一笔持仓复制到每条规则上。
 */
export function positionText(symbolState: SymbolState, ruleId?: string): string {
  const position = symbolState.position;
  if (!position) return "空仓";
  const quantity = Number(position.quantity);
  if (!Number.isFinite(quantity) || quantity === 0) return "空仓";
  const ownerRule = positionRuleId(symbolState);
  if (ruleId && ruleId !== "—" && ownerRule && ownerRule !== ruleId) return "空仓";
  return `${directionLabel(position.direction)} ${position.quantity} 手 · ${position.contract}`;
}

function hasPositionFor(symbolState: SymbolState, ruleId?: string): boolean {
  const position = symbolState.position;
  if (!position || Number(position.quantity) === 0) return false;
  const ownerRule = positionRuleId(symbolState);
  return !(ruleId && ruleId !== "—" && ownerRule && ownerRule !== ruleId);
}

function lastBarText(symbolState: SymbolState, ruleId: string): string {
  const rule = symbolState.rules?.[ruleId];
  const bars = rule?.last_bars && Object.keys(rule.last_bars).length ? rule.last_bars : symbolState.last_bars;
  if (!bars || !Object.keys(bars).length) return "—";
  return Object.entries(bars)
    .map(([tf, ts]) => `${tf} ${shortTime(ts)}`)
    .join(" · ");
}

/** bar 来源文案：只翻译已知值，未知值原样回显（不猜）。 */
export function barSourceLabel(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "未声明";
  if (value === "ctp") return "CTP";
  if (value === "tq") return "TQ";
  if (value === "tq_fallback") return "TQ 回退";
  return value;
}

/** bar 来源标签色：TQ 回退必须黄色，不得与 CTP 同色。 */
export function barSourceTagType(value: string | null | undefined): "default" | "info" | "success" | "warning" {
  if (value === "ctp") return "success";
  if (value === "tq") return "info";
  if (value === "tq_fallback") return "warning";
  return "default";
}

/** 暂停原因（DATA_GAP reason_code）：只映射已知码，未知码不编造中文含义。 */
export function barSourceAlertText(value: string | null | undefined): string | null {
  if (!value) return null;
  if (value === "BAR_SOURCE_UNAVAILABLE") {
    return "K 线来源不可用：CTP/TQ 均无可用正式行情，已暂停该品种新开仓";
  }
  return null;
}

/** CTP-E：bar 源暂停原因（可见展示）；未知码原样回显，不编造中文含义。 */
export function barBlockedReasonText(value: string | null | undefined): string | null {
  if (!value) return null;
  if (value === "BAR_SOURCE_UNAVAILABLE") {
    return "K 线来源暂停：CTP/TQ 均无可用正式行情，已阻断新开仓";
  }
  return value;
}

export function shortTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

/** 状态 → 监控行；每品种每规则一行（多规则独立阶段/原因）。 */
export function buildMonitorRows(state: InstanceStateResponse | null | undefined, instance: StrategyInstance | null | undefined): MonitorRow[] {
  if (!state) return [];
  const rows: MonitorRow[] = [];
  for (const [symbol, symbolState] of Object.entries(state.symbols ?? {})) {
    const ruleEntries = Object.entries(symbolState.rules ?? {});
    const ruleIds = ruleEntries.length ? ruleEntries.map(([ruleId]) => ruleId) : ["—"];
    for (const ruleId of ruleIds) {
      const rule = ruleId === "—" ? null : symbolState.rules[ruleId];
      const updatedAt = rule?.updated_at ?? symbolState.updated_at ?? null;
      rows.push({
        key: `${symbol}:${ruleId}`,
        accountId: instance?.account_id ?? null,
        symbol,
        ruleId,
        phase: rule?.phase ?? null,
        phaseDeclared: rule ? _declared(symbolState, ruleId, "phase") : false,
        machineState: rule?.machine_state ?? null,
        machineStateDeclared: rule ? _declared(symbolState, ruleId, "machine_state") : false,
        reason: rule?.reason ?? null,
        reasonDeclared: rule ? _declared(symbolState, ruleId, "reason") : false,
        positionText: positionText(symbolState, ruleId),
        hasPosition: hasPositionFor(symbolState, ruleId),
        dataGap: Boolean(rule?.data_gap) || Boolean(symbolState.data_gap),
        errorState: rule?.error_state ?? "NORMAL",
        updatedAt,
        lastEventSeq: rule?.last_event_seq ?? 0,
        lastBarText: lastBarText(symbolState, ruleId),
        barSource: rule?.bar_source ?? symbolState.bar_source ?? null,
        barSourceDeclared: (rule?.bar_source ?? symbolState.bar_source ?? null) !== null || symbolState.declared?.[`${ruleId}.bar_source`] === true,
        lastBarSource: rule?.last_bar_source ?? symbolState.last_bar_source ?? null,
        lastBarTs: rule?.last_bar_ts ?? symbolState.last_bar_ts ?? null,
        barBlockedReason: rule?.bar_blocked_reason ?? symbolState.bar_blocked_reason ?? null,
      });
    }
  }
  rows.sort((a, b) => a.symbol.localeCompare(b.symbol) || a.ruleId.localeCompare(b.ruleId));
  return rows;
}

/** 统计条：品种数 / 运行中品种 / 异常品种 / 最近更新。
 *
 *  `instanceActive=false`（实例非 STARTING/RECOVERING/RUNNING）时运行中恒为 0，
 *  不用「实例全局状态」冒充每品种阶段；运行中只表示该品种不是全规则数据缺口。
 */
export function monitorStats(rows: MonitorRow[], instanceActive = true): MonitorStats {
  const bySymbol = new Map<string, MonitorRow[]>();
  for (const row of rows) {
    const list = bySymbol.get(row.symbol) ?? [];
    list.push(row);
    bySymbol.set(row.symbol, list);
  }
  let active = 0;
  let abnormal = 0;
  for (const list of bySymbol.values()) {
    const gap = list.every((row) => row.dataGap);
    if (!gap) active += 1;
    if (list.some((row) => row.dataGap || row.errorState !== "NORMAL")) abnormal += 1;
  }
  let updatedAt: string | null = null;
  for (const row of rows) {
    if (!row.updatedAt) continue;
    if (!updatedAt || Date.parse(row.updatedAt) > Date.parse(updatedAt)) updatedAt = row.updatedAt;
  }
  return {
    symbolCount: bySymbol.size,
    activeSymbols: instanceActive ? active : 0,
    abnormalSymbols: abnormal,
    updatedAt,
    rowCount: rows.length,
  };
}

/** 内置阶段（英文枚举或中文）→ 统一中文；自定义阶段保留用户命名。 */
const PHASE_LABELS: Record<string, string> = {
  holding: "持仓",
  HOLDING: "持仓",
  entering: "建仓",
  ENTERING: "建仓",
  entry: "建仓",
  ENTRY: "建仓",
  opening: "建仓",
  OPENING: "建仓",
  exiting: "离场",
  EXITING: "离场",
  exit: "离场",
  EXIT: "离场",
  closing: "离场",
  CLOSING: "离场",
  watching: "观察",
  WATCHING: "观察",
  watch: "观察",
  WATCH: "观察",
  idle: "空闲",
  IDLE: "空闲",
  flat: "空仓",
  FLAT: "空仓",
};

export function phaseTagText(row: MonitorRow): string {
  if (!row.phaseDeclared) return "未声明";
  const phase = row.phase?.trim();
  if (!phase) return "—";
  return PHASE_LABELS[phase] ?? phase;
}

export function phaseTagType(row: MonitorRow): "default" | "success" | "warning" | "error" | "info" {
  if (!row.phaseDeclared) return "default";
  if (row.dataGap || row.errorState !== "NORMAL") return "error";
  const label = phaseTagText(row);
  if (label === "离场") return "warning";
  if (label === "建仓") return "success";
  return "info";
}

/* ---------------- 状态事件 ---------------- */

const EVENT_TYPE_LABEL: Record<string, string> = {
  BAR_EVALUATED: "K 线评估",
  CONDITION_TRUE: "条件成立",
  STATE_TRANSITION: "状态转移",
  PHASE_CHANGED: "阶段变更",
  ACTION_INTENT_CREATED: "意图创建",
  INTENT_EXECUTING: "意图执行中",
  INTENT_EXECUTED: "意图成交",
  RESTING_CANCEL_REQUESTED: "限价撤单请求",
  RESTING_EXPIRED: "限价挂单到期",
  INTENT_REJECTED: "意图被拒",
  INTENT_CANCELLED: "意图取消",
  INTENT_SUPERSEDED: "意图被替代",
  INTENT_UNKNOWN: "意图未知",
  OWNERSHIP_ACQUIRED: "持仓归属",
  OWNERSHIP_RELEASED: "归属释放",
  ROLL_OWNERSHIP_MOVED: "换月归属",
  PLAN_DRIFT: "执行计划漂移",
  POSITION_HELD_BLOCKED: "持仓阻止",
  EXTERNAL_POSITION_BLOCKED: "外部持仓阻止",
  DATA_GAP: "数据缺口",
  DATA_GAP_RECOVERED: "数据恢复",
  LATE_BAR_DROPPED: "迟到 K 线丢弃",
  BAR_FINAL_CONFLICT: "K 线冲突",
  BAR_LATE_SOURCE_DROPPED: "迟到源丢弃",
  RECOVERY_STARTED: "恢复开始",
  RECOVERY_COMPLETED: "恢复完成",
  STATE_INVALID: "状态非法",
  RISK_REJECTED: "风控拒绝",
  ACCOUNT_MISMATCH: "账号不匹配",
};

export type EventCategory = "阶段" | "信号" | "订单" | "成交" | "风控" | "错误";

const EVENT_CATEGORY: Record<string, EventCategory> = {
  STATE_TRANSITION: "阶段",
  PHASE_CHANGED: "阶段",
  CONDITION_TRUE: "信号",
  BAR_EVALUATED: "信号",
  ACTION_INTENT_CREATED: "订单",
  INTENT_EXECUTING: "订单",
  INTENT_CANCELLED: "订单",
  RESTING_CANCEL_REQUESTED: "订单",
  RESTING_EXPIRED: "订单",
  INTENT_SUPERSEDED: "订单",
  INTENT_EXECUTED: "成交",
  OWNERSHIP_ACQUIRED: "成交",
  OWNERSHIP_RELEASED: "成交",
  ROLL_OWNERSHIP_MOVED: "成交",
  INTENT_REJECTED: "风控",
  RISK_REJECTED: "风控",
  POSITION_HELD_BLOCKED: "风控",
  EXTERNAL_POSITION_BLOCKED: "风控",
  ACCOUNT_MISMATCH: "风控",
  PLAN_DRIFT: "风控",
  DATA_GAP: "错误",
  STATE_INVALID: "错误",
  BAR_FINAL_CONFLICT: "错误",
  LATE_BAR_DROPPED: "错误",
  INTENT_UNKNOWN: "错误",
};

export function eventLabel(eventType: string): string {
  return EVENT_TYPE_LABEL[eventType] ?? eventType;
}

export function eventCategory(eventType: string): EventCategory {
  return EVENT_CATEGORY[eventType] ?? "错误";
}

export function categoryTagType(category: EventCategory): "default" | "success" | "warning" | "error" | "info" {
  if (category === "成交") return "success";
  if (category === "风控") return "warning";
  if (category === "错误") return "error";
  if (category === "订单") return "info";
  return "default";
}

/** 事件摘要：优先 payload 的可读字段，不展开整段 OHLC。 */
export function eventSummary(event: StrategyStateEvent): string {
  const payload = event.payload ?? {};
  const parts: string[] = [];
  if (typeof payload.from === "string" || typeof payload.to === "string") {
    parts.push(`${payload.from ?? "—"} → ${payload.to ?? "—"}`);
  }
  if (typeof payload.direction === "string") parts.push(`方向 ${directionLabel(payload.direction)}`);
  if (typeof payload.quantity === "string" || typeof payload.quantity === "number") {
    parts.push(`${payload.quantity} 手`);
  }
  if (typeof payload.cancel_reason === "string") parts.push(`取消原因 ${payload.cancel_reason}`);
  if (typeof payload.bar_source === "string") {
    parts.push(`K 线来源 ${barSourceLabel(payload.bar_source)}`);
  }
  if (typeof payload.reason_code === "string") {
    parts.push(barSourceAlertText(payload.reason_code) ?? `原因码 ${payload.reason_code}`);
  }
  const price = payload.price ?? payload.fill_price ?? payload.avg_price;
  if (typeof price === "string" || typeof price === "number") {
    // 成交价可核对：与执行开盘时间、信号 bar 时间同屏展示。
    parts.push(`成交价 ${price}`);
    if (payload.execution_price_source === "bar_open") parts.push("下一根开盘价");
  }
  if (typeof payload.order_id === "string") parts.push(`订单 ${payload.order_id}`);
  if (typeof payload.client_order_id === "string") parts.push(`挂单 ${payload.client_order_id}`);
  if (typeof payload.limit_price === "string" || typeof payload.limit_price === "number") {
    parts.push(`限价 ${payload.limit_price}`);
  }
  if (typeof payload.ttl_bars === "number") parts.push(`TTL ${payload.ttl_bars} 根`);
  if (typeof payload.ttl_remaining === "number") parts.push(`剩余 ${payload.ttl_remaining} 根`);
  if (typeof payload.order_ids === "string" && payload.order_ids) {
    parts.push(`订单 ${payload.order_ids}`);
  }
  if (event.reason && !parts.some((part) => part.includes(event.reason as string))) {
    parts.push(event.reason);
  }
  return parts.join(" · ") || "—";
}

export interface EventTimes {
  /** 信号 bar 闭合时间（payload.signal_bar_close_ts 优先）。 */
  signal: string | null;
  /** 下一根执行周期开盘时间（payload.execution_open_ts）；无则 null。 */
  execution: string | null;
  /** 事件/柜台回报时间。 */
  event: string | null;
}

function _payloadTime(payload: Record<string, unknown> | undefined, key: string): string | null {
  const value = payload?.[key];
  return typeof value === "string" && value ? value : null;
}

/** 事件时间：信号 bar 闭合、执行开盘、事件时间三者分开，不混用。 */
export function eventTimes(event: StrategyStateEvent): EventTimes {
  return {
    signal: _payloadTime(event.payload, "signal_bar_close_ts") ?? event.bar_close_ts ?? null,
    execution: _payloadTime(event.payload, "execution_open_ts"),
    event: event.ts ?? null,
  };
}

/** 事件时间文案：信号/阶段看信号 bar 闭合；其余分列信号 bar / 执行开盘 / 事件回报。 */
export function eventTimeText(event: StrategyStateEvent): string {
  const times = eventTimes(event);
  const category = eventCategory(event.event_type);
  if (category === "信号" || category === "阶段") {
    return times.signal ? `信号 K 线收盘 ${shortTime(times.signal)}` : `事件 ${shortTime(times.event)}`;
  }
  const parts: string[] = [];
  if (times.signal) parts.push(`信号 K 线 ${shortTime(times.signal)}`);
  if (times.execution) parts.push(`执行开盘 ${shortTime(times.execution)}`);
  parts.push(`事件 ${shortTime(times.event)}`);
  return parts.join(" · ");
}

export function sortEventsNewest(events: StrategyStateEvent[]): StrategyStateEvent[] {
  return [...events].sort((a, b) => {
    if (a.seq !== b.seq) return b.seq - a.seq;
    return Date.parse(b.ts ?? "") - Date.parse(a.ts ?? "");
  });
}

export function sortEventsOldest(events: StrategyStateEvent[]): StrategyStateEvent[] {
  return [...events].sort((a, b) => {
    if (a.seq !== b.seq) return a.seq - b.seq;
    return Date.parse(a.ts ?? "") - Date.parse(b.ts ?? "");
  });
}

export function eventTypeOptions(): { label: string; value: string }[] {
  return Object.entries(EVENT_TYPE_LABEL).map(([value, label]) => ({ label, value }));
}
