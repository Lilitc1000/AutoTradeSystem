/** 保护单纯函数（W12-B / S-05 / S-06）：tick 对齐、触发价边界、合约分组、OCO 组。
 *
 *  约束来源：
 *  - C07/C08/C09：触发价必须按 `tick_size` 对齐；多头止损 ≤ 均价−1tick、
 *    止盈 ≥ 均价+1tick，空头反向（422 PRICE_NOT_ALIGNED_TICK / TRIGGER_PRICE_OUT_OF_RANGE）；
 *  - S-05：合约按品种分组下拉、方向由持仓自动带出、无持仓禁建、数量整数；
 *  - ui 基线 V23：K 线止损/止盈线按 tick 对齐、可拖动、松手二次确认、越界禁止。
 *
 *  纯函数，无 Vue/DOM 依赖；边界校验与后端同口径（前端只做预防，最终以后端为准）。
 */

import type { InstrumentItem } from "../api/market";
import type { ProtectiveKind } from "../api/protective_orders";
import type { Position } from "../api/types";
import { fmt } from "./order";

/** 保护单价格是否允许人工编辑（唯一判定，列表按钮与 K 线拖线共用）。
 *
 *  只读三种情况：
 *  - 非 ARMED（已触发/已撤销/已成交/失败）；
 *  - 旧 trailing 数据（trailing_mode ≠ NONE，新数据一律 NONE）；
 *  - 策略维护的保护单（instance_id 非空，价格由策略重算，人工改价会冲突）。
 *
 *  ⚠️ 两处入口必须同源：曾经 K 线只判断 trailing_mode，策略单在列表只读、
 *  在图上却能拖动改价（W12-B P1）。
 */
export function canEditProtectivePrice(row: {
  status: string;
  trailing_mode: string;
  instance_id?: string | null;
}): boolean {
  return row.status === "ARMED" && row.trailing_mode === "NONE" && !row.instance_id;
}

/** K 线止盈/止损线（W12-B / S-05）；editable 由 canEditProtectivePrice 判定。 */
export interface ProtectiveLine {
  id: number;
  contract: string;
  kind: ProtectiveKind;
  trigger_price: number;
  quantity: number;
  direction: "LONG" | "SHORT";
  oco_group: string | null;
  editable: boolean;
}

/** K 线拖线松手后抛出的候选价格（父组件做 tick 对齐/越界校验/二次确认）。 */
export interface ProtectiveDragPayload {
  id: number;
  contract: string;
  kind: ProtectiveKind;
  price: number;
}

/** 合约代码 → 品种代码（`rb2701` → `rb`；行情合约可能带交易所前缀）。 */
export function symbolOfContract(contract: string): string {
  const text = contract.trim();
  const bare = text.includes(".") ? text.slice(text.lastIndexOf(".") + 1) : text;
  return bare.replace(/[0-9]+$/, "") || bare;
}

/** tick_size 的小数位（0.5 → 1；0.02 → 2；1 → 0）。非法值按 2 位兜底。 */
export function tickPrecision(tickSize: string | number | null | undefined): number {
  const value = Number(tickSize);
  if (!Number.isFinite(value) || value <= 0) return 2;
  const text = String(value);
  const dot = text.indexOf(".");
  if (dot < 0) return 0;
  // 浮点 toString 可能带长尾（0.30000000000000004），最多取 6 位
  return Math.min(6, text.length - dot - 1);
}

/** 触发价展示：按 tick_size 的小数位截断并去掉无意义尾零。
 *
 *  后端 Decimal 序列化会保留列 scale（如 `"1.00000000"`、`"3500.0000"`），
 *  直接插值会原样透出；这里统一按 tick 精度渲染（tick 缺失时按数值有效小数位，
 *  最多 6 位），如 `1.00000000 → "1"`、`0.02 tick 下 3500.5 → "3,500.5"`。
 */
export function fmtPrice(
  value: string | number | null | undefined,
  tickSize?: string | number | null,
): string {
  if (value === null || value === undefined || value === "") return "--";
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  const tick = Number(tickSize);
  const maxDigits = Number.isFinite(tick) && tick > 0 ? tickPrecision(tick) : 6;
  return num.toLocaleString("zh-CN", {
    minimumFractionDigits: 0,
    maximumFractionDigits: maxDigits,
  });
}

/** 保护单数量展示：手数恒为整数（后端 `"1.0000"` → `"1"`），千分位分隔。 */
export function fmtQuantity(value: string | number | null | undefined): string {
  return fmt(value, 0);
}

/** 对齐到最近的 tick 整数倍（用于松手后规范化拖动价格）。 */
export function alignToTick(price: number, tickSize: number): number {
  if (!Number.isFinite(price) || !Number.isFinite(tickSize) || tickSize <= 0) return price;
  const ticks = Math.round(price / tickSize);
  return Number((ticks * tickSize).toFixed(tickPrecision(tickSize)));
}

/** 是否已在 tick 网格上（浮点容差 1e-9）。 */
export function isAlignedToTick(price: number, tickSize: number): boolean {
  if (!Number.isFinite(price) || !Number.isFinite(tickSize) || tickSize <= 0) return false;
  return Math.abs(alignToTick(price, tickSize) - price) < 1e-9;
}

export interface TriggerBounds {
  /** 允许的最小触发价；null = 该方向无下限。 */
  min: number | null;
  /** 允许的最大触发价；null = 该方向无上限。 */
  max: number | null;
}

/** 触发价相对持仓均价的边界（与 C07/C08 后端口径一致）。 */
export function triggerBounds(
  direction: "LONG" | "SHORT",
  kind: ProtectiveKind,
  avgPrice: number | null,
  tickSize: number,
): TriggerBounds {
  if (
    avgPrice === null ||
    !Number.isFinite(avgPrice) ||
    avgPrice <= 0 ||
    !Number.isFinite(tickSize) ||
    tickSize <= 0
  ) {
    return { min: null, max: null };
  }
  const lower = alignToTick(avgPrice - tickSize, tickSize);
  const upper = alignToTick(avgPrice + tickSize, tickSize);
  if (direction === "LONG") {
    return kind === "STOP_LOSS" ? { min: null, max: lower } : { min: upper, max: null };
  }
  return kind === "STOP_LOSS" ? { min: upper, max: null } : { min: null, max: lower };
}

/** 触发价校验：正数 → tick 对齐 → 相对均价边界。返回中文错误（就近字段展示）或 null。 */
export function validateTriggerPrice(params: {
  direction: "LONG" | "SHORT";
  kind: ProtectiveKind;
  price: number | null;
  avgPrice: number | null;
  tickSize: number;
}): string | null {
  const { direction, kind, price, avgPrice, tickSize } = params;
  if (price === null || !Number.isFinite(price) || price <= 0) return "触发价必须为正数";
  if (!Number.isFinite(tickSize) || tickSize <= 0) return "缺少最小变动价位，无法校验触发价";
  if (!isAlignedToTick(price, tickSize)) {
    return `触发价需按最小变动价位 ${tickSize} 对齐`;
  }
  if (avgPrice === null || !Number.isFinite(avgPrice) || avgPrice <= 0) return null;
  const bounds = triggerBounds(direction, kind, avgPrice, tickSize);
  const side = direction === "LONG" ? "多头" : "空头";
  const label = kind === "STOP_LOSS" ? "止损" : "止盈";
  if (bounds.max !== null && price > bounds.max + 1e-9) {
    return `${side}${label}触发价需 ≤ 持仓均价−1tick（${fmtPrice(bounds.max, tickSize)}）`;
  }
  if (bounds.min !== null && price < bounds.min - 1e-9) {
    return `${side}${label}触发价需 ≥ 持仓均价+1tick（${fmtPrice(bounds.min, tickSize)}）`;
  }
  return null;
}

/** 数量校验：整数、≥1、且不超过该方向持仓量（保护单只减仓）。 */
export function validateProtectiveQuantity(
  quantity: number | null,
  positionQuantity: number,
): string | null {
  if (quantity === null || !Number.isFinite(quantity) || !Number.isInteger(quantity) || quantity <= 0) {
    return "数量必须为正整数";
  }
  if (Number.isFinite(positionQuantity) && positionQuantity > 0 && quantity > positionQuantity) {
    return `数量不能超过该方向持仓（${positionQuantity} 手）`;
  }
  return null;
}

export interface ContractPosition {
  contract: string;
  symbol: string;
  direction: "LONG" | "SHORT";
  quantity: number;
  avg_price: number | null;
}

/** 某合约的持仓摘要（同合约多空并存时取第一行方向；防御性聚合同方向数量）。 */
export function positionSummaryFor(positions: Position[], contract: string): ContractPosition | null {
  const rows = positions.filter((row) => row.contract === contract && Number(row.quantity) > 0);
  if (rows.length === 0) return null;
  const head = rows[0];
  const quantity = rows
    .filter((row) => row.direction === head.direction)
    .reduce((sum, row) => sum + Number(row.quantity || 0), 0);
  const avg = head.avg_price === null || head.avg_price === "" ? null : Number(head.avg_price);
  return {
    contract: head.contract,
    symbol: head.symbol || symbolOfContract(head.contract),
    direction: head.direction,
    quantity,
    avg_price: avg !== null && Number.isFinite(avg) ? avg : null,
  };
}

export type ContractGroupOption = {
  type: "group";
  key: string;
  label: string;
  children: { label: string; value: string }[];
};

/** 合约下拉：按品种分组，只列当前账号有持仓的合约（无持仓禁建保护单）。
 *
 *  后端没有“全部月份合约”列表接口，保护单又必须基于持仓——用持仓合约是
 *  唯一真实且不会误导用户的数据源（不发明接口）。
 */
export function buildContractOptions(
  positions: Position[],
  instruments: InstrumentItem[],
): ContractGroupOption[] {
  const bySymbol = new Map<string, Position[]>();
  for (const position of positions) {
    const quantity = Number(position.quantity);
    if (!position.contract || !Number.isFinite(quantity) || quantity <= 0) continue;
    const symbol = position.symbol || symbolOfContract(position.contract);
    const list = bySymbol.get(symbol) ?? [];
    // 同合约多空并存时只保留第一行（锁仓被出口规则禁止，正常不会出现）
    if (!list.some((row) => row.contract === position.contract)) list.push(position);
    bySymbol.set(symbol, list);
  }
  return [...bySymbol.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([symbol, rows]) => {
      const name = instruments.find((item) => item.symbol === symbol)?.name ?? symbol;
      return {
        type: "group" as const,
        key: `g:${symbol}`,
        label: `${name} · ${symbol}`,
        children: rows
          .sort((a, b) => a.contract.localeCompare(b.contract))
          .map((row) => ({
            label: `${row.contract} · ${row.direction === "LONG" ? "多" : "空"} ${fmt(row.quantity, 0)} 手`,
            value: row.contract,
          })),
      };
    });
}

/** 前端生成 OCO 组编号（服务端只存字符串，不解析格式）。 */
export function newOcoGroup(now = Date.now(), rand = Math.random): string {
  const suffix = Math.floor(rand() * 1_000_000)
    .toString(36)
    .padStart(4, "0");
  return `oco-${now.toString(36)}-${suffix}`;
}

/** 保护单触发行情来源（CTP-D）：只接受后端允许的两个值。 */
export type TriggerQuoteSource = "ctp" | "tq_fallback";

/** 触发来源文案：ARMED 固定「未触发」；已触发但来源缺失显示「来源未记录」，
 *  不得把 null 说成 CTP 或「未触发」。 */
export function triggerQuoteSourceLabel(
  source: string | null | undefined,
  status?: string,
): string {
  if (status === "ARMED") return "未触发";
  if (source === "ctp") return "CTP";
  if (source === "tq_fallback") return "TQ 回退";
  if (status && isProtectiveTriggered(status)) return "来源未记录";
  return "—";
}

/** 来源标签色：TQ 回退必须是黄色，与 CTP 区分。 */
export function triggerQuoteSourceType(
  source: string | null | undefined,
): "default" | "success" | "warning" {
  if (source === "ctp") return "success";
  if (source === "tq_fallback") return "warning";
  return "default";
}

/** P0/P1 风控原因码 → 中文（只映射保护单已知码；未知码不编造）。 */
const PROTECTIVE_ALERT_TEXT: Record<string, string> = {
  PROTECTIVE_TD_UNAVAILABLE: "TD 不可用：保持保护中，无法报单",
  PROTECTIVE_QUOTE_UNAVAILABLE: "无可用报价：无 CTP 且 TQ 过期/缺失",
  PROTECTIVE_FALLBACK_REJECTED: "TQ 回退被拒：TQ 过期/合约不符/已收盘",
  PROTECTIVE_QUOTE_FALLBACK: "TQ 回退（≤5s，reduce-only）",
};

/** 从行 error/风控事件文本中匹配保护单原因码；未匹配返回 null（不猜测）。 */
export function protectiveAlertText(value: string | null | undefined): string | null {
  if (!value) return null;
  for (const [code, text] of Object.entries(PROTECTIVE_ALERT_TEXT)) {
    if (value.includes(code)) return text;
  }
  return null;
}

/** CTP-E：最近一次保护单风控判定（后端并行补 last_risk_*；旧响应缺失为 null）。 */
const PROTECTIVE_RISK_LABEL: Record<string, string> = {
  PROTECTIVE_TD_UNAVAILABLE: "TD 不可用",
  PROTECTIVE_QUOTE_UNAVAILABLE: "无 CTP / TQ 过期",
  PROTECTIVE_FALLBACK_REJECTED: "TQ 回退被拒",
  PROTECTIVE_QUOTE_FALLBACK: "TQ 回退（reduce-only）",
};

export interface ProtectiveRiskInfo {
  rule: string | null;
  severity: string | null;
  detail: string | null;
  /** 已知原因码的中文短标签；未知码原样回显，不编造。 */
  label: string | null;
}

export function protectiveRiskInfo(row: {
  last_risk_rule?: string | null;
  last_risk_severity?: string | null;
  last_risk_detail?: string | null;
  severity?: string | null;
  detail?: string | null;
}): ProtectiveRiskInfo {
  const rule = row.last_risk_rule ?? null;
  const severity = row.last_risk_severity ?? row.severity ?? null;
  const detail = row.last_risk_detail ?? row.detail ?? null;
  return {
    rule,
    severity,
    detail,
    label: rule ? (PROTECTIVE_RISK_LABEL[rule] ?? rule) : null,
  };
}

/** 风控严重度标签色：P0 红 / P1 黄 / 其他灰。 */
export function protectiveRiskType(
  severity: string | null | undefined,
): "default" | "warning" | "error" {
  if (severity === "P0") return "error";
  if (severity === "P1") return "warning";
  return "default";
}

/** 行是否已触发/执行（仅用于展示判断；ARMED 绝不显示「已触发」）。 */
export function isProtectiveTriggered(status: string): boolean {
  return status === "TRIGGERED" || status === "EXECUTING" || status === "FILLED";
}
