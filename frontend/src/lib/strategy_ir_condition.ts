/** 策略向导的条件树草稿：结构构造、周期重定向、自然语言预览与 IR 翻译。
 *
 *  职责：把 AND/OR/NOT + CMP 草稿树翻译成后端 IR 条件结构；条件求值一律以
 *  后端为准，本模块只构造结构、做纯展示与引用周期收集。
 *
 *  关键约束：
 *  - 条件树根统一为 AND 组（历史/单周期 IR 的根 CMP 会被包一层，语义等价）；
 *  - 空组不生成恒真条件：`conditionToIr` 返回 null，由校验阻断；
 *  - 引用周期只统计 BAR_FIELD/INDICATOR，CONST/PARAM/POSITION 不计入。
 */

import {
  BAR_FIELD_LABEL,
  CMP_LABEL,
  POSITION_FIELD_LABEL,
  defaultIndicatorParams,
  indicatorLabel,
  type CmpOp,
  type IrCondition,
  type IrOperand,
  type OperandKind,
} from "./strategy_ir_types";
import { intValue, nextGeneratedId } from "./strategy_ir_utils";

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
    id: nextGeneratedId("group"),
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
    id: nextGeneratedId("cmp"),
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

export function operandToIr(operand: OperandDraft): IrOperand {
  if (operand.kind === "BAR_FIELD") {
    return {
      kind: "BAR_FIELD",
      field: operand.field,
      tf: operand.tf,
      offset: Math.max(0, intValue(operand.offset, 0)),
    };
  }
  if (operand.kind === "INDICATOR") {
    const defaults = defaultIndicatorParams(operand.name);
    const params: Record<string, number | string> = { ...defaults, ...operand.params };
    // 后端要求指标参数为整数（boll.band 除外）；缺失参数按指标默认值补齐，
    // 与预览（MA20/RSI14…）保持一致，不能静默回退成 period=1。
    for (const key of Object.keys(params)) {
      if (key !== "band") params[key] = intValue(params[key], intValue(defaults[key], 1));
    }
    return {
      kind: "INDICATOR",
      name: operand.name,
      params,
      tf: operand.tf,
      offset: Math.max(0, intValue(operand.offset, 0)),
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
