/** 策略详情表单/订阅的纯逻辑（从 StrategyDetailView 抽出，供 composable/组件复用）。
 *
 *  约束：
 *  - 纯函数，不依赖 Vue/DOM/store；副作用（formError/riskError/editorTab）由调用方施加。
 *  - `buildVersionPayload` 的返回结构保留原有校验顺序与中文文案，避免行为漂移；
 *    `submitAttempted=true` 表示已进入字段级校验阶段（调用方应标记「尝试保存」）。
 */

import type { StrategyDetail, StrategyDryRunDraftInput, StrategyVersion, StrategyVersionPayload } from "../../../api/strategies";
import { riskPayload, validateRiskForm, type RiskFormValue } from "../../../lib/risk_limits";
import { isAutoUniverse, staticUniverseSymbols } from "../../../lib/rollingUniverse";
import type { StrategyPlan } from "../../../lib/strategy_ir";

export type StrategyEditorTab = "rules" | "params" | "code" | "monitor" | "backtest";

export interface SubscriptionDraft {
  symbol: string;
  interval: string;
}

export interface BuildVersionPayloadInput {
  detail: StrategyDetail | null;
  version: StrategyVersion | null;
  currentVersion: number | null;
  paramFormValues: Record<string, unknown>;
  paramAllErrors: Record<string, string>;
  riskForm: RiskFormValue;
  riskEditable: boolean;
  editorCode: string;
  editorChangelog: string;
  schemaObject: Record<string, unknown>;
}

export interface VersionPayloadFailure {
  ok: false;
  /** 展示给用户的错误；riskError 场景为 null（错误只落在风控表单内）。 */
  message: string | null;
  /** 已清空旧错误并进入字段级校验：调用方需标记 paramSubmitAttempted。 */
  submitAttempted: boolean;
  /** 需要切换的 tab（字段错误 → params；CODE 入口错误 → code）。 */
  tab?: StrategyEditorTab;
  /** 风控表单内错误。 */
  riskError?: string;
}

export type BuildVersionPayloadResult = { ok: true; payload: StrategyVersionPayload } | VersionPayloadFailure;

/**
 * 保存与运行检查共用的版本 payload（INV-B2-06/D8）：
 * params/params_schema/plan/ir/source_code/entrypoints 必须同源，禁止两套构造。
 */
export function buildVersionPayload(input: BuildVersionPayloadInput): BuildVersionPayloadResult {
  const { detail, version, currentVersion } = input;
  if (!detail || !version) {
    return { ok: false, message: "请先选择要保存/检查的版本", submitAttempted: false };
  }
  // 历史版本行可能早于 PLAN 落库；仅当前版本可回退到详情顶层快照。
  const versionPlan = version.plan ?? (version.version === currentVersion ? (detail.plan ?? null) : null);
  if (!versionPlan) {
    return {
      ok: false,
      message: "该版本缺少执行计划，不能保存新版本；请通过新建向导创建策略",
      submitAttempted: false,
    };
  }
  const versionKind = version.kind ?? "LEGACY";

  const values = input.paramFormValues;
  // 字段级内联错误（R-03/INV-B2-04）：先标记尝试保存，让所有字段错误可见，再阻断。
  const firstFieldError = Object.values(input.paramAllErrors)[0] ?? null;
  if (firstFieldError) {
    return {
      ok: false,
      message: firstFieldError,
      submitAttempted: true,
      tab: "params",
    };
  }
  const riskMessage = input.riskEditable ? validateRiskForm(input.riskForm) : null;
  if (riskMessage) {
    return { ok: false, message: null, submitAttempted: true, riskError: riskMessage };
  }

  const params: Record<string, unknown> = { ...values };
  // 风控随版本保存；关闭维度提交 null（§8.2.2）。运行中只读时不改动版本已有 risk。
  if (input.riskEditable) params.risk = riskPayload(input.riskForm);

  if (versionKind === "IR") {
    const versionIr = version.ir ?? (version.version === currentVersion ? (detail.ir ?? null) : null);
    if (!versionIr) {
      return {
        ok: false,
        message: "该规则策略版本缺少规则定义本体，不能保存新版本；请通过新建向导创建策略",
        submitAttempted: true,
      };
    }
    // IR 新版本：PLAN/IR 必须原样携带；不提交 code。params_schema 以后端 IR 规范化为准。
    return {
      ok: true,
      payload: {
        mode: "IR",
        plan: versionPlan,
        ir: versionIr,
        params,
        changelog: input.editorChangelog.trim(),
      },
    };
  }
  if (versionKind === "CODE") {
    // 入口映射来自版本持久化列，禁止按源码类声明顺序推断；
    // 旧版本未持久化 entrypoints 时只能新建 CODE 版本。
    const entrypoints = version.code_entrypoints ?? detail.code_entrypoints;
    const ruleIds = versionPlan.rules.map((rule) => rule.id);
    if (!entrypoints || !ruleIds.length || ruleIds.some((id) => !entrypoints[id]) || Object.keys(entrypoints).length !== ruleIds.length) {
      return {
        ok: false,
        message: "该代码策略版本缺少可用的代码入口映射（code.entrypoints），不能保存新版本；请新建代码策略版本",
        submitAttempted: true,
        tab: "code",
      };
    }
    // CODE 新版本：PLAN + source_code + code.entrypoints（不再发旧 code 字符串）。
    return {
      ok: true,
      payload: {
        mode: "CODE",
        plan: versionPlan,
        source_code: input.editorCode,
        entrypoints,
        params_schema: input.schemaObject,
        params,
        changelog: input.editorChangelog.trim(),
      },
    };
  }
  return {
    ok: false,
    message: "历史策略只读，不能保存新版本",
    submitAttempted: true,
  };
}

/** 同一版本 payload → dry-run 草稿请求（不落库；sample_profile 固定 default）。 */
export function buildDryRunDraft(payload: StrategyVersionPayload): StrategyDryRunDraftInput {
  if (payload.mode === "CODE") {
    return {
      mode: "CODE",
      plan: payload.plan,
      source_code: payload.source_code,
      code: { entrypoints: payload.entrypoints },
      params_schema: payload.params_schema,
      params: payload.params,
      sample_profile: "default",
    };
  }
  return {
    mode: "IR",
    plan: payload.plan,
    ir: payload.ir,
    params: payload.params,
    sample_profile: "default",
  };
}

/** 订阅行校验：至少一行、品种/周期非空、品种@周期不重复。 */
export function validateSubscriptionRows(rows: SubscriptionDraft[]): string | null {
  if (!rows.length) return "至少需要一个订阅";
  const seen = new Set<string>();
  for (const row of rows) {
    if (!row.symbol || !row.interval) return "订阅品种和周期都不能为空";
    const key = `${row.symbol}@${row.interval}`;
    if (seen.has(key)) return `订阅 ${key} 重复`;
    seen.add(key);
  }
  return null;
}

/** 按 PLAN universe × 评估周期预填订阅；空集合回退到 rb@15m。 */
export function prefillSubscriptionRows(symbols: string[], intervals: string[]): SubscriptionDraft[] {
  const safeSymbols = symbols.length ? symbols : ["rb"];
  const safeIntervals = intervals.length ? intervals : ["15m"];
  const rows: SubscriptionDraft[] = [];
  for (const symbol of safeSymbols) {
    for (const interval of safeIntervals) rows.push({ symbol, interval });
  }
  return rows;
}

/** 实例所选版本的 PLAN（旧版本缺少版本快照时回退详情顶层）。 */
export function instancePlanOf(detail: StrategyDetail | null, version: StrategyVersion | null, currentVersion: number | null): StrategyPlan | null {
  const fallback = version && version.version === currentVersion ? (detail?.plan ?? null) : null;
  return version?.plan ?? fallback ?? detail?.plan ?? null;
}

/** 实例订阅可选品种：手动 PLAN universe 优先后端详情 universe；自动跟踪不提供手动订阅品种。 */
export function instanceSymbolsOf(plan: StrategyPlan | null, detail: StrategyDetail | null): string[] {
  if (plan && isAutoUniverse(plan.universe)) return [];
  const fromPlan = staticUniverseSymbols(plan?.universe);
  const symbols = fromPlan.length ? fromPlan : (detail?.universe ?? []);
  return [...new Set(symbols.filter(Boolean))];
}

/** 实例订阅可选周期：PLAN evaluation 去重；未声明时回退 15m。 */
export function instanceIntervalsOf(plan: StrategyPlan | null): string[] {
  const evaluation = plan?.timeframes?.evaluation ?? [];
  const values = evaluation.filter(Boolean);
  return values.length ? [...new Set(values)] : ["15m"];
}

/** 详情页共享的操作锁状态（保存/检查/启停互斥）。 */
export type StrategyBusyState = "" | "check" | "save" | "switch" | "delete" | "delete-strategy" | "start" | "stop";
