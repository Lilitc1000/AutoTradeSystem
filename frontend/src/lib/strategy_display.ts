/** 策略列表展示（S-08）：品种/周期摘要与实例聚合状态。
 *
 *  数据来源只有后端契约字段：
 *  - 品种：策略 `universe` + 实例 `subscriptions[].symbol`（实例可能覆盖更多品种）；
 *  - 周期：实例 `subscriptions[].interval`（列表契约不返回周期，不能在前端编造）；
 *  - 运行状态：C10 `instance_summary`（任一 ACTIVE=running；全 STOPPED=stopped；否则 mixed）。
 *
 *  纯函数、可直接单测。
 */

import type { InstanceSummary, StrategyBrief, StrategyInstance } from "../api/strategies";

export const ACTIVE_INSTANCE_STATUSES = ["STARTING", "RECOVERING", "RUNNING"] as const;

export type StrategyRunState = "running" | "stopped" | "mixed";

export function isActiveInstanceStatus(status: string): boolean {
  return (ACTIVE_INSTANCE_STATUSES as readonly string[]).includes(status);
}

/** 本地聚合（详情/历史数据缺少 instance_summary 时兜底；规则与后端 C10 一致）。 */
export function summarizeInstances(statuses: string[]): InstanceSummary {
  const total = statuses.length;
  const running = statuses.filter(isActiveInstanceStatus).length;
  const state: StrategyRunState = running > 0
    ? "running"
    : total === 0 || statuses.every((status) => status === "STOPPED")
      ? "stopped"
      : "mixed";
  return { total, running, mixed: running > 0 && running < total, status: state };
}

/** 列表/详情共用的运行状态：优先后端聚合，缺失时用实例本地聚合。 */
export function runStateOf(
  summary: InstanceSummary | null | undefined,
  instances?: StrategyInstance[] | null,
): InstanceSummary {
  if (summary) return summary;
  return summarizeInstances((instances ?? []).map((item) => item.status));
}

export function runStateLabel(state: StrategyRunState): string {
  if (state === "running") return "运行中";
  if (state === "mixed") return "部分运行";
  return "已停止";
}

/** 品种/周期摘要，如“5 个品种 · 3 个周期”；没有实例时标注周期未配置。 */
export function strategySummaryText(
  universe: string[] | null | undefined,
  instances: StrategyInstance[] | null | undefined,
): string {
  const symbols = new Set<string>();
  for (const symbol of universe ?? []) {
    const text = String(symbol ?? "").trim();
    if (text) symbols.add(text);
  }
  const periods = new Set<string>();
  for (const instance of instances ?? []) {
    for (const item of instance.subscriptions ?? []) {
      const symbol = String(item.symbol ?? "").trim();
      if (symbol) symbols.add(symbol);
      const interval = String(item.interval ?? "").trim();
      if (interval) periods.add(interval);
    }
  }
  const symbolText = symbols.size ? `${symbols.size} 个品种` : "未绑定品种";
  const periodText = periods.size ? `${periods.size} 个周期` : "周期未配置";
  return `${symbolText} · ${periodText}`;
}

/** 该策略的实例（`strategy_pk` 与详情 `id` 对应）。 */
export function instancesOf(
  instances: StrategyInstance[] | null | undefined,
  strategyPk: number | null | undefined,
): StrategyInstance[] {
  if (strategyPk === null || strategyPk === undefined) return [];
  return (instances ?? []).filter((item) => item.strategy_pk === strategyPk);
}

/** R-22/R-24：回测新建默认选中的用户策略。
 *  优先本人默认副本（`source_template_key` 非空），否则第一条用户策略；
 *  列表为空时返回空串，页面提示先到策略库创建。 */
export function defaultStrategyId(strategies: StrategyBrief[] | null | undefined): string {
  const list = strategies ?? [];
  const seeded = list.find((item) => Boolean(item.source_template_key));
  return (seeded ?? list[0])?.strategy_id ?? "";
}
