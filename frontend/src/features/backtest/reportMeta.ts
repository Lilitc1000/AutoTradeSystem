/** 回测报告 meta 展示（批次 3 A4 + A5 / R-11.12，纯函数）。
 *
 *  后端三路报告（内置/CODE/IR）统一输出 `execution_interval` / `signal_intervals` /
 *  `roll_applicable|roll_status|roll_reason|roll_count|roll_executed_count`；
 *  历史报告缺字段时**后端不伪造**，由本模块渲染层兜底：
 *
 *  - 内置任务周期缺失：由 `run.interval_minutes` 推导执行/信号周期；
 *  - 用户/IR 或历史任务缺失：字段显示「不适用」，note 统一解释「历史任务未记录」，
 *    不得显示 `-`，也不在三个字段重复同一长文案；
 *  - 换月三态：
 *      UNAVAILABLE/NO_ROLL_DATA      → 无换月数据
 *      NOT_APPLICABLE/NO_EVENT_DATA  → 不适用（该品种无换月事件）
 *      APPLIED/NO_EVENT_IN_RANGE     → 区间内无换月
 *      APPLIED                       → 真实次数
 *  - 旧报告只有 `roll_count`：显示次数并标注「历史任务未记录适用性」；
 *    连 `roll_count` 都没有：显示「不适用」，note 统一解释原因。
 *
 *  本文件不依赖 Vue/DOM，可直接单测。
 */

import { intervalLabelFromMinutes } from "./scan";

/** 历史字段统一短文案；原因由 `roll.detailText`（report-meta-note）说明一次。 */
export const LEGACY_META_TEXT = "不适用";
export const LEGACY_ROLL_NOTE = "历史任务未记录适用性";

const _ROLL_UNAVAILABLE = "UNAVAILABLE";
const _ROLL_NOT_APPLICABLE = "NOT_APPLICABLE";
const _ROLL_APPLIED = "APPLIED";
const _ROLL_REASON_NO_ROLL_DATA = "NO_ROLL_DATA";
const _ROLL_REASON_NO_EVENT_DATA = "NO_EVENT_DATA";
const _ROLL_REASON_NO_EVENT_IN_RANGE = "NO_EVENT_IN_RANGE";
const _ROLL_REASON_DISABLED = "ROLL_DISABLED";

export interface ReportTimeframeMeta {
  /** 真实执行周期；缺失为 null（展示见 `executionText`）。 */
  executionInterval: string | null;
  signalIntervals: string[];
  executionApplicable: boolean;
  signalIntervalsApplicable: boolean;
  executionText: string;
  signalIntervalsText: string;
}

export interface ReportRollMeta {
  /** true=换月适用；false=不适用/无数据；null=历史报告未记录适用性。 */
  applicable: boolean | null;
  status: string | null;
  reason: string | null;
  count: number | null;
  executedCount: number | null;
  legacy: boolean;
  /** 摘要条/指标卡用的短文案。 */
  shortText: string;
  /** tooltip 用的解释文案；必须包含「为什么」。 */
  detailText: string;
}

export interface ReportMeta {
  timeframe: ReportTimeframeMeta;
  roll: ReportRollMeta;
}

function _string(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function _boolean(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function _number(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function _stringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string" && item.trim() !== "");
}

function _timeframeMeta(
  config: Record<string, unknown>,
  isBuiltin: boolean,
  intervalMinutes: number | null,
): ReportTimeframeMeta {
  const derived = isBuiltin ? intervalLabelFromMinutes(intervalMinutes) : null;

  const rawExecution = _string(config.execution_interval);
  const executionApplicable = _boolean(config.execution_interval_applicable);
  let executionInterval: string | null = null;
  if (rawExecution && executionApplicable !== false) {
    executionInterval = rawExecution;
  } else if (derived) {
    executionInterval = derived;
  }

  const rawSignals = _stringList(config.signal_intervals);
  const signalApplicable = _boolean(config.signal_intervals_applicable);
  let signalIntervals: string[] = [];
  if (rawSignals.length > 0 && signalApplicable !== false) {
    signalIntervals = rawSignals;
  } else if (derived) {
    signalIntervals = [derived];
  }

  return {
    executionInterval,
    signalIntervals,
    executionApplicable: executionInterval !== null,
    signalIntervalsApplicable: signalIntervals.length > 0,
    executionText: executionInterval ?? LEGACY_META_TEXT,
    signalIntervalsText: signalIntervals.length ? signalIntervals.join(" / ") : LEGACY_META_TEXT,
  };
}

function _rollMeta(config: Record<string, unknown>): ReportRollMeta {
  const count = _number(config.roll_count);
  const executedCount = _number(config.roll_executed_count);
  const applicable = _boolean(config.roll_applicable);
  const status = _string(config.roll_status);
  const reason = _string(config.roll_reason);

  if (applicable !== null || status !== null) {
    const isApplicable = applicable === true || (applicable === null && status === _ROLL_APPLIED);
    if (isApplicable) {
      if (reason === _ROLL_REASON_NO_EVENT_IN_RANGE) {
        return {
          applicable: true,
          status,
          reason,
          count: count ?? 0,
          executedCount,
          legacy: false,
          shortText: "区间内无换月",
          detailText: "换月适用；所选区间内没有换月事件",
        };
      }
      const realCount = count ?? 0;
      const executedText = executedCount === null ? "" : `，已执行 ${executedCount} 次`;
      return {
        applicable: true,
        status: status ?? _ROLL_APPLIED,
        reason,
        count: realCount,
        executedCount,
        legacy: false,
        shortText: String(realCount),
        detailText: `换月适用；区间内 ${realCount} 次事件${executedText}`,
      };
    }

    if (status === _ROLL_UNAVAILABLE || reason === _ROLL_REASON_NO_ROLL_DATA) {
      return {
        applicable: false,
        status: status ?? _ROLL_UNAVAILABLE,
        reason: reason ?? _ROLL_REASON_NO_ROLL_DATA,
        count,
        executedCount,
        legacy: false,
        shortText: "无换月数据",
        detailText: "换月不适用：换月事件文件缺失（无换月数据）",
      };
    }
    if (reason === _ROLL_REASON_DISABLED) {
      return {
        applicable: false,
        status: status ?? _ROLL_NOT_APPLICABLE,
        reason,
        count,
        executedCount,
        legacy: false,
        shortText: "不适用",
        detailText: "换月不适用：该任务已关闭换月（roll_mode=none）",
      };
    }
    return {
      applicable: false,
      status: status ?? _ROLL_NOT_APPLICABLE,
      reason: reason ?? _ROLL_REASON_NO_EVENT_DATA,
      count,
      executedCount,
      legacy: false,
      shortText: "不适用",
      detailText: "换月不适用：该品种没有换月事件数据",
    };
  }

  // 历史报告：没有适用性字段，只能用 roll_count 是否存判断。
  if (count !== null) {
    return {
      applicable: null,
      status: null,
      reason: null,
      count,
      executedCount,
      legacy: true,
      shortText: `${count}（${LEGACY_ROLL_NOTE}）`,
      detailText: `历史任务仅记录换月事件数 ${count}，未记录适用性`,
    };
  }
  return {
    applicable: null,
    status: null,
    reason: null,
    count: null,
    executedCount,
    legacy: true,
    shortText: LEGACY_META_TEXT,
    detailText: "历史任务未记录执行周期、信号周期与换月信息",
  };
}

export interface BuildReportMetaOptions {
  /** 当前任务是否内置策略（内置缺失周期时可由 interval_minutes 推导）。 */
  isBuiltin: boolean;
  intervalMinutes: number | null;
}

/** 解析报告 config → 展示 meta；不修改后端字段，不伪造缺失值。 */
export function buildReportMeta(
  config: Record<string, unknown> | null | undefined,
  options: BuildReportMetaOptions,
): ReportMeta {
  const safeConfig = config ?? {};
  return {
    timeframe: _timeframeMeta(safeConfig, options.isBuiltin, options.intervalMinutes),
    roll: _rollMeta(safeConfig),
  };
}
