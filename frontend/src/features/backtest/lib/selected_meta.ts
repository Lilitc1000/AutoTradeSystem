/** 回测详情 meta 派生纯函数（F5-B1，从 BacktestView 抽取，输出不变）。
 *
 *  请求复权口径与实际口径不一致时按 reason 说明“不适用”，不把请求值当已生效；
 *  未知 reason 回退通用文案，不直出后端编码。
 */

import type { BacktestReport, BacktestRunSummary } from "../../../api/backtest";
import { buildReportMeta, type ReportMeta } from "../reportMeta";
import { rollAdjustLabel, rollAdjustNotApplicableText } from "../scan";

export interface SelectedMeta {
  strategyName: string;
  reportMeta: ReportMeta;
  rollVerified: number;
  rollUnverified: number;
  rollTqsdk: number;
  rollMappingExceptions: number;
  rollAdjust: string;
  rollAdjustActual: string | null;
  rollAdjustRequested: string | null;
}

export function buildSelectedMeta(
  run: BacktestRunSummary | null,
  report: BacktestReport | null,
): SelectedMeta {
  const cfg = report?.config ?? {};
  const actualAdjust = rollAdjustLabel(cfg.roll_adjust);
  const requestedAdjust = rollAdjustLabel(cfg.roll_adjust_requested);
  const applicable =
    typeof cfg.roll_adjust_applicable === "boolean" ? cfg.roll_adjust_applicable : null;
  return {
    strategyName: String(cfg.strategy_name ?? cfg.strategy_type ?? "-"),
    reportMeta: buildReportMeta(cfg, {
      isBuiltin: run?.strategy_id === "TREND_ATR",
      intervalMinutes: run?.interval_minutes ?? null,
    }),
    rollVerified: Number(cfg.roll_verified ?? 0),
    rollUnverified: Number(cfg.roll_unverified ?? 0),
    rollTqsdk: Number(cfg.roll_tqsdk ?? 0),
    rollMappingExceptions: Number(cfg.roll_mapping_exceptions ?? 0),
    rollAdjust:
      applicable === false
        ? rollAdjustNotApplicableText(cfg.roll_adjust_reason)
        : (actualAdjust ?? "历史任务未记录"),
    rollAdjustActual: actualAdjust,
    rollAdjustRequested: requestedAdjust,
  };
}
