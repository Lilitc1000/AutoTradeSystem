/** 新建回测表单的默认值与静态选项（F5-B3，纯数据/纯函数）。 */

import type { SelectOption } from "naive-ui";
import { DEFAULT_ROLL_ADJUST, ROLL_ADJUST_OPTIONS } from "../scan";

export interface BacktestCreateForm {
  strategyId: string;
  version: number | null;
  symbolKeys: string[];
  signalIntervals: string[];
  executionInterval: string;
  /** B-5：换月复权口径；默认值与选项统一来自 features/backtest/scan.ts。 */
  rollAdjust: string;
  capital: string;
  riskPct: string;
  stopMultiplier: string;
  paramValues: Record<string, unknown>;
  /** R-11.3：YYYY-MM-DD（NDatePicker formatted-value），null = 全部历史。 */
  startDate: string | null;
  endDate: string | null;
}

/** 新建/重开弹窗的统一初始值；避免在多处手写同一组默认值。 */
export function defaultCreateForm(): BacktestCreateForm {
  return {
    strategyId: "",
    version: null,
    symbolKeys: [],
    signalIntervals: ["15m", "60m"],
    executionInterval: "1m",
    rollAdjust: DEFAULT_ROLL_ADJUST,
    capital: "1000000",
    riskPct: "0.01",
    stopMultiplier: "2",
    paramValues: {},
    startDate: null,
    endDate: null,
  };
}

export const SIGNAL_INTERVAL_OPTIONS = ["1m", "5m", "15m", "30m", "60m", "4h", "day"].map(
  (value) => ({ label: value, value }),
);

export const EXECUTION_INTERVAL_OPTIONS = [
  { label: "1m", value: "1m" },
  { label: "3m", value: "3m" },
  { label: "5m", value: "5m" },
];

/** 与扫描共用同一套 label/value；这里只适配 Naive UI 的 SelectOption。 */
export const ROLL_ADJUST_SELECT_OPTIONS: SelectOption[] = ROLL_ADJUST_OPTIONS.map((item) => ({
  label: item.label,
  value: item.value,
}));
