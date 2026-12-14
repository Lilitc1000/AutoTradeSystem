/** 策略详情展示辅助（从 StrategyDetailView 抽出）。
 *
 *  只做「数据 → 展示文案/标签色」映射，不含请求与 Vue 状态；纯函数可直接单测。
 *  注意：`fmtTime` 是 view 局部格式化，语义不与通用格式化合并。
 */

import type { DryRunErrorItem, StrategyInstance, StrategyKind } from "../../../api/strategies";
import {
  cooldownText,
  irActionLabels,
  irActionText,
  irConditionText,
  type IrDisplayAction,
} from "../../../lib/strategy_ir";
import type { StrategyRunState } from "../../../lib/strategy_display";

type IrRule = Record<string, unknown>;

export function irRulesOf(detail: { ir?: Record<string, unknown> | null } | null): IrRule[] {
  const raw = detail?.ir?.rules;
  return Array.isArray(raw)
    ? raw.filter((item): item is IrRule => typeof item === "object" && item !== null)
    : [];
}

export function irRuleOf(rules: IrRule[], ruleId: string): IrRule | null {
  return rules.find((item) => String(item.id ?? "") === ruleId) ?? null;
}

export function irActions(rule: IrRule | null): IrDisplayAction[] {
  if (!rule || !Array.isArray(rule.actions)) return [];
  return rule.actions.map(irActionText);
}

export function irConditions(rule: IrRule | null): string {
  return rule ? irConditionText(rule.conditions) : "—";
}

export function irTimeframes(rule: IrRule | null): string {
  if (!rule || !Array.isArray(rule.timeframes)) return "—";
  return rule.timeframes.map(String).join(" / ");
}

export function irEvaluateOn(rule: IrRule | null): string {
  if (!rule || !Array.isArray(rule.evaluate_on)) return "—";
  return rule.evaluate_on.map(String).join(" / ");
}

export function irExecution(rule: IrRule | null): string {
  const execution = rule?.execution;
  if (!execution || typeof execution !== "object") return "—";
  const mode = String((execution as Record<string, unknown>).mode ?? "");
  return mode === "next_open" ? "下一根开盘执行" : mode || "—";
}

export function irCooldown(rule: IrRule | null): string {
  return cooldownText(rule?.cooldown);
}

/** 规则摘要只给动作类型；用完整 IR 回填 lots 等细节，与状态机表格文案一致。
 *  IR 缺失（CODE/LEGACY）或旧响应缺字段时安全降级为「—」，不得把 undefined 渲染给用户。 */
export function actionLabels(types: string[] | null | undefined, rule: IrRule | null): string {
  if (!types || !types.length) return "—";
  return irActionLabels(rule, types).join(" / ");
}

/** 执行时点枚举 → 中文（规则卡只展示用户能理解的时点）。 */
export function executionModeLabel(mode: string | null | undefined): string {
  if (!mode) return "—";
  if (mode === "next_open") return "下一根开盘";
  return mode;
}

export function kindLabel(kind: StrategyKind | null | undefined): string {
  if (kind === "IR") return "规则策略";
  if (kind === "CODE") return "代码策略";
  return "历史策略";
}

export function statusType(
  status: string,
): "default" | "success" | "warning" | "error" | "info" {
  if (status === "RUNNING") return "success";
  if (status === "STARTING" || status === "RECOVERING") return "warning";
  if (status === "FAILED" || status === "ERROR") return "error";
  if (status === "STOPPED") return "default";
  return "info";
}

export function runTagType(state: StrategyRunState): "success" | "warning" | "default" {
  if (state === "running") return "success";
  if (state === "mixed") return "warning";
  return "default";
}

export function subscriptionsText(inst: StrategyInstance): string {
  return (inst.subscriptions ?? []).map((item) => `${item.symbol}@${item.interval}`).join(" / ");
}

/** 实例启动时冻结的 R-10 上限（只读）。 */
export function frozenRiskText(inst: StrategyInstance): string {
  const raw = inst.risk_limits;
  if (!raw) return "风控未冻结";
  const fmt = (value: unknown): string => {
    if (value === null) return "关闭";
    const number = Number(value);
    return Number.isFinite(number) ? `${Math.round(number * 10000) / 100}%` : "—";
  };
  return `风控 ${fmt(raw.max_symbol_margin_pct)} / ${fmt(raw.max_total_margin_pct)}`;
}

/** 错误来源定位：layer 单独以标签展示，这里只补充 symbol/rule 等定位信息。 */
export function dryRunErrorScope(item: DryRunErrorItem): string {
  return [item.symbol, item.rule_id]
    .filter((value): value is string => Boolean(value))
    .join(" · ");
}

export interface OwnerTextOptions {
  selfId: number | null;
  isAdmin: boolean;
}

export interface StrategyOwnerFields {
  owner_id?: number | null;
  owner_username?: string | null;
}

/** 归属展示：不显示数字 ID；本人显示“我的策略”，admin 看他人显示 username。 */
export function ownerText(
  item: StrategyOwnerFields | null,
  options: OwnerTextOptions,
): string {
  if (!item) return "";
  const selfId = options.selfId;
  if (item.owner_id !== null && item.owner_id !== undefined && item.owner_id === selfId) {
    return "我的策略";
  }
  if (item.owner_username) return item.owner_username;
  if (item.owner_id === null || item.owner_id === undefined) {
    return options.isAdmin ? "" : "我的策略";
  }
  return "其他用户";
}

export function fmtTime(value: string | null | undefined): string {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}
