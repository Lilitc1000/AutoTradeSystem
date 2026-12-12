/** 后端规范化 Strategy IR → 只读展示（条件/动作/状态机/冷却/来源）。
 *
 *  职责：详情页与规则 Tab 把后端 IR 渲染成中文可读文本，不用于执行。
 *  后端字段缺失时安全降级为「未声明/—」，不伪造语义（例如动作摘要无 lots
 *  时只显示「开多」，不输出 undefined）。
 */

import {
  BAR_FIELD_LABEL,
  CMP_LABEL,
  POSITION_FIELD_LABEL,
  indicatorLabel,
  type CmpOp,
} from "./strategy_ir_types";
import { intValue, isPlainObject } from "./strategy_ir_utils";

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
  if (!isPlainObject(value)) return "未声明条件";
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
  if (!isPlainObject(value)) return "—";
  const kind = String(value.kind ?? "");
  if (kind === "BAR_FIELD") {
    return BAR_FIELD_LABEL[String(value.field)] ?? String(value.field ?? "—");
  }
  if (kind === "INDICATOR") {
    const params = isPlainObject(value.params) ? value.params : {};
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
  if (!isPlainObject(value)) return { type: "", text: "—" };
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
  if (!isPlainObject(rule)) return [];
  const actions: Record<string, unknown>[] = [];
  const push = (value: unknown): void => {
    if (!Array.isArray(value)) return;
    for (const item of value) {
      if (isPlainObject(item)) actions.push(item);
    }
  };
  push(rule.actions);
  const machine = rule.state_machine;
  if (isPlainObject(machine) && isPlainObject(machine.states)) {
    for (const state of Object.values(machine.states)) {
      if (!isPlainObject(state) || !Array.isArray(state.on)) continue;
      // ❌ 不能把 state.on 数组里的转移对象（{to, when, actions}）当动作收集；
      //    只有转移自身的 actions 才是动作。
      for (const transition of state.on) {
        if (isPlainObject(transition)) push(transition.actions);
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
  if (!isPlainObject(rule)) return [];
  const machine = rule.state_machine;
  if (!isPlainObject(machine)) return [];
  const states = isPlainObject(machine.states) ? machine.states : {};
  const rows: IrDisplayTransition[] = [];
  for (const [state, raw] of Object.entries(states)) {
    const transitions = isPlainObject(raw) && Array.isArray(raw.on) ? raw.on : [];
    if (!transitions.length) {
      rows.push({ state, to: "—", when: "无转移", actions: [] });
      continue;
    }
    for (const transition of transitions) {
      if (!isPlainObject(transition)) continue;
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
  if (!isPlainObject(cooldown)) return "未声明";
  const open = intValue(cooldown.after_open_bars, 0);
  const close = intValue(cooldown.after_close_bars, 0);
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
