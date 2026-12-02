/** 策略运行检查（dry-run）展示与错误映射（R-09/B2）。
 *
 *  - 纯函数：后端 200 响应与失败错误体的 `context` 同构，统一归一成 `DryRunReport`；
 *  - 错误文案面向用户：错误码 → 中文摘要 + 下一步动作，**不展示 `API /...` 原文**；
 *    后端结构化 `message` 已是中文可读时可直接使用（非 `API ` 前缀）；
 *  - 错误码/状态映射与后端 `strategy_dry_run_gate._STATUS_BY_CODE` 对齐；
 *  - 不在这里发请求、不依赖 Vue，方便 Vitest 直接覆盖。
 */

import {
  StrategyApiError,
  type DryRunActionItem,
  type DryRunErrorItem,
  type DryRunLogItem,
  type DryRunSample,
  type StrategyDryRunResponse,
} from "../api/strategies";
import { ApiAbortError, ApiTimeoutError } from "../api/client";

export interface DryRunLayerView {
  name: string;
  ok: boolean;
  /** IR 的 sandbox 层不使用 bwrap，后端返回 applicable=false；不得当作“通过”展示。 */
  applicable: boolean;
  /** 不适用原因（后端 details.reason）；适用层为 null。 */
  reason: string | null;
  durationMs: number | null;
}

export interface DryRunReport {
  verdict: string;
  durationMs: number | null;
  layers: DryRunLayerView[];
  actions: DryRunActionItem[];
  logs: DryRunLogItem[];
  errors: DryRunErrorItem[];
  sample: DryRunSample | null;
}

export interface DryRunErrorInfo {
  /** 一句话摘要（失败卡片/保存/启动错误条使用）。 */
  summary: string;
  /** 下一步动作；失败明细已展示时用来代替 summary。 */
  hint: string;
  /** 失败体自带的 layers/actions/logs/errors；基础设施错误为 null。 */
  report: DryRunReport | null;
  code: string | null;
  status: number | null;
}

interface ErrorText {
  title: string;
  hint: string;
}

const ERROR_TEXT: Record<string, ErrorText> = {
  STRATEGY_DRY_RUN_FAILED: {
    title: "运行检查未通过",
    hint: "按上方错误修正策略后重新运行检查；未通过时保存与启动会被拒绝。",
  },
  STRATEGY_DRY_RUN_TOO_LARGE: {
    title: "策略内容超过运行检查大小上限",
    hint: "请精简源码/参数后重试；不会截断内容后执行。",
  },
  STRATEGY_DRY_RUN_BUSY: {
    title: "运行检查繁忙",
    hint: "并发检查已满，本次未排队；请稍后重试。",
  },
  STRATEGY_DRY_RUN_UNAVAILABLE: {
    title: "运行检查服务不可用",
    hint: "本次操作已安全拒绝；请稍后重试，持续出现请联系管理员检查验证服务。",
  },
  STRATEGY_DRY_RUN_TIMEOUT: {
    title: "运行检查超时",
    hint: "沙箱或样例模拟超时，已终止本次检查；请检查策略是否存在死循环后重试。",
  },
  STRATEGY_NOT_FOUND: {
    title: "策略或版本不存在，或无权访问",
    hint: "请返回策略库确认策略与版本后重试。",
  },
  DRY_RUN_INPUT_CONFLICT: {
    title: "运行检查输入冲突",
    hint: "已保存版本与草稿不能同时提交；请刷新页面后重试。",
  },
  DRY_RUN_INPUT_INVALID: {
    title: "运行检查输入不合法",
    hint: "请检查策略版本/模式与必填契约后重试。",
  },
  DRY_RUN_SAMPLE_UNAVAILABLE: {
    title: "样例数据不可用",
    hint: "当前环境无法构造确定性样例（品种/合约元数据缺失）；本次操作已被拒绝，请联系管理员。",
  },
  DRY_RUN_REPLAY_ERROR: {
    title: "运行检查回放失败",
    hint: "样例回放未完成；请检查策略代码/参数后重试。",
  },
  DRY_RUN_INTERNAL_ERROR: {
    title: "运行检查内部错误",
    hint: "本次操作已安全拒绝；请重试，持续出现请联系管理员。",
  },
};

const STATUS_TEXT: Record<number, ErrorText> = {
  404: ERROR_TEXT.STRATEGY_NOT_FOUND,
  413: ERROR_TEXT.STRATEGY_DRY_RUN_TOO_LARGE,
  422: ERROR_TEXT.STRATEGY_DRY_RUN_FAILED,
  429: ERROR_TEXT.STRATEGY_DRY_RUN_BUSY,
  503: ERROR_TEXT.STRATEGY_DRY_RUN_UNAVAILABLE,
  504: ERROR_TEXT.STRATEGY_DRY_RUN_TIMEOUT,
};

const LAYER_LABELS: Record<string, string> = {
  static: "静态检查",
  sandbox: "沙箱启动",
  simulation: "样例模拟",
};

const ACTION_LABELS: Record<string, string> = {
  OPEN: "开仓",
  CLOSE: "平仓",
  CLOSE_ALL: "全部平仓",
  REVERSE: "反手",
  REDUCE: "减仓",
  SET_PROTECTIVE: "设置保护单",
  UPDATE_PROTECTIVE: "更新保护单",
  CANCEL: "撤单",
};

const DIRECTION_LABELS: Record<string, string> = {
  LONG: "多",
  SHORT: "空",
  NET: "净",
};

const ACTION_STATUS_LABELS: Record<string, string> = {
  EXECUTED: "已模拟成交",
  REJECTED: "已拒绝",
  CANCELLED: "已取消",
  SUPERSEDED: "已被取代",
  PENDING: "待执行",
  EXECUTING: "执行中",
};

function _record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function _array<T>(value: unknown): T[] {
  return Array.isArray(value) ? (value as T[]) : [];
}

function _number(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function _layers(value: unknown): DryRunLayerView[] {
  const record = _record(value);
  if (!record) return [];
  const out: DryRunLayerView[] = [];
  for (const [name, raw] of Object.entries(record)) {
    const layer = _record(raw);
    if (!layer) continue;
    out.push({
      name,
      ok: Boolean(layer.ok),
      applicable: layer.applicable !== false,
      reason:
        typeof layer.reason === "string" && layer.reason.trim() ? layer.reason.trim() : null,
      durationMs: _number(layer.duration_ms),
    });
  }
  return out;
}

/** 200 响应 → 展示模型。 */
export function reportFromResponse(response: StrategyDryRunResponse): DryRunReport {
  return {
    verdict: String(response.verdict ?? (response.ok ? "PASS" : "FAIL")),
    durationMs: _number(response.duration_ms),
    layers: _layers(response.layers),
    actions: _array<DryRunActionItem>(response.actions),
    logs: _array<DryRunLogItem>(response.logs),
    errors: _array<DryRunErrorItem>(response.errors),
    sample: _record(response.sample) as DryRunSample | null,
  };
}

/** 失败错误体的 `context` → 展示模型；无结构时返回 null（如 503/504）。 */
export function reportFromContext(context: Record<string, unknown> | null): DryRunReport | null {
  if (!context) return null;
  const layers = _layers(context.layers);
  const actions = _array<DryRunActionItem>(context.actions);
  const logs = _array<DryRunLogItem>(context.logs);
  const errors = _array<DryRunErrorItem>(context.errors);
  const sample = _record(context.sample) as DryRunSample | null;
  if (!layers.length && !actions.length && !logs.length && !errors.length && !sample) {
    return null;
  }
  return {
    verdict: String(context.verdict ?? "FAIL"),
    durationMs: _number(context.duration_ms),
    layers,
    actions,
    logs,
    errors,
    sample,
  };
}

/** 是否为运行检查/统一 fail-closed 错误（保存、启动门禁会返回同一套 code）。 */
export function isDryRunFailure(error: unknown): boolean {
  if (error instanceof StrategyApiError) {
    const code = error.code ?? "";
    if (code.startsWith("STRATEGY_DRY_RUN") || code.startsWith("DRY_RUN")) return true;
    return [413, 429, 503, 504].includes(error.status);
  }
  return false;
}

/** 后端结构化 message 可安全展示：非空且不是 API 原文兜底。 */
function _safeBackendMessage(error: StrategyApiError): string | null {
  const message = error.message.trim();
  if (!message || message.startsWith("API ")) return null;
  return message;
}

/** 运行检查错误 → 中文摘要/下一步/可选明细。 */
export function dryRunErrorInfo(error: unknown): DryRunErrorInfo {
  if (error instanceof ApiAbortError) {
    return {
      summary: "已取消运行检查",
      hint: "已放弃本次检查，未保存或启动任何内容；可重新运行。",
      report: null,
      code: null,
      status: null,
    };
  }
  if (error instanceof ApiTimeoutError) {
    return {
      summary: "运行检查超时",
      hint: "前端等待超时，已放弃本次检查；请重试，若持续超时请检查验证服务。",
      report: null,
      code: null,
      status: null,
    };
  }
  if (error instanceof StrategyApiError) {
    const code = error.code;
    const text = (code ? ERROR_TEXT[code] : undefined) ?? STATUS_TEXT[error.status];
    const report = reportFromContext(error.context);
    if (!text) {
      return {
        summary: "运行检查失败，请稍后重试",
        hint: "本次操作未生效；请重试，持续出现请联系管理员。",
        report,
        code,
        status: error.status,
      };
    }
    const detail =
      code === "STRATEGY_DRY_RUN_FAILED" ||
      code === "DRY_RUN_INPUT_INVALID" ||
      code === "DRY_RUN_INPUT_CONFLICT" ||
      code === "STRATEGY_DRY_RUN_TOO_LARGE"
        ? _safeBackendMessage(error)
        : null;
    return {
      summary: detail ? `${text.title}：${detail}` : text.title,
      hint: text.hint,
      report,
      code,
      status: error.status,
    };
  }
  return {
    summary: "运行检查失败，请稍后重试",
    hint: "本次操作未生效；请重试，持续出现请联系管理员。",
    report: null,
    code: null,
    status: null,
  };
}

/** 保存/启动失败文案：dry-run 错误给专属映射，其它错误只展示可读中文，不回显 API 原文。 */
export function operationErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiAbortError) return "操作已取消";
  if (error instanceof ApiTimeoutError) return error.message;
  if (isDryRunFailure(error)) return dryRunErrorInfo(error).summary;
  if (error instanceof StrategyApiError) {
    return _safeBackendMessage(error) ?? fallback;
  }
  return fallback;
}

export function verdictLabel(verdict: string): string {
  if (verdict === "PASS") return "检查通过";
  if (verdict === "FAIL") return "检查未通过";
  return verdict || "未知结果";
}

export function verdictTagType(verdict: string): "success" | "error" | "warning" {
  if (verdict === "PASS") return "success";
  if (verdict === "FAIL") return "error";
  return "warning";
}

export function layerLabel(name: string): string {
  return LAYER_LABELS[name] ?? name;
}

/** 不适用层的统一文案：IR 的 sandbox 只在内存回放，不能显示“沙箱启动 通过”。
 *  后端 reason 可能变化，这里按层名 + 语义归一，避免把实现细节直接抛给用户。 */
function layerNotApplicableReason(layer: DryRunLayerView): string {
  if (layer.name === "sandbox" && /IR|内存|replay/i.test(layer.reason ?? "")) {
    return "IR 内存回放";
  }
  return layer.reason ?? "该层不适用";
}

/** 层状态文案：不适用 ≠ 通过/未通过；可测的纯函数，模板不再自行拼三元表达式。 */
export function layerStateText(layer: DryRunLayerView): string {
  if (!layer.applicable) return `不适用（${layerNotApplicableReason(layer)}）`;
  return layer.ok ? "通过" : "未通过";
}

/** 失败明细 → 可操作下一步：优先识别入口映射，其次按失败层给建议。 */
export function dryRunErrorsNextStep(errors: DryRunErrorItem[]): string {
  const entrypointMissing = errors.some((item) => {
    const code = (item.code ?? "").toUpperCase();
    return code.includes("ENTRY") || item.message.includes("入口类");
  });
  if (entrypointMissing) {
    return "请核对源码入口类与 PLAN 规则 id 的映射（如规则 main 对应入口类 MainRule），修正后重新运行检查；未通过时保存与启动会被拒绝。";
  }
  const layers = new Set(errors.map((item) => item.layer));
  if (layers.has("static")) {
    return "请修正源码、PLAN 或入口映射后重新运行检查；未通过时保存与启动会被拒绝。";
  }
  if (layers.has("sandbox")) {
    return "请检查策略代码是否抛异常、超时或占用资源过多，修正后重新运行检查；未通过时保存与启动会被拒绝。";
  }
  if (layers.has("simulation")) {
    return "请检查信号、订单意图与风控配置，修正后重新运行检查；未通过时保存与启动会被拒绝。";
  }
  return "请按上方错误修正策略后重新运行检查；未通过时保存与启动会被拒绝。";
}

export function actionLabel(action: DryRunActionItem): string {
  const name = ACTION_LABELS[action.action] ?? action.action;
  const direction = DIRECTION_LABELS[action.direction] ?? action.direction;
  return direction ? `${name} ${direction}` : name;
}

export function actionStatusLabel(status: string): string {
  return ACTION_STATUS_LABELS[status] ?? status;
}

/** 样例摘要：品种/周期/根数 + 固定“样例模拟”声明，不冒充真实行情。 */
export function sampleText(sample: DryRunSample | null): string {
  if (!sample) return "";
  const symbols = (sample.symbols ?? []).filter(Boolean);
  const timeframes = (sample.timeframes ?? []).filter(Boolean);
  const parts: string[] = [];
  if (symbols.length) parts.push(symbols.join(" / "));
  if (timeframes.length) parts.push(timeframes.join(" / "));
  if (typeof sample.bars === "number") parts.push(`${sample.bars} 根`);
  if (parts.length === 0) return "";
  const simulated = sample.simulated === false ? "" : "（样例模拟，不连接行情/柜台）";
  return `样例：${parts.join(" · ")}${simulated}`;
}
