/** backtest feature 出口：页面、扫描表单与报告 meta。 */
export { default as BacktestView } from "./BacktestView.vue";
/** backtest feature 出口：扫描表单/弹窗与报告 meta 展示。 */
export { default as ScanModal } from "./ScanModal.vue";
export { scanApi, ScanError } from "./api";
export type {
  ScanFailureRow,
  ScanPayload,
  ScanResponse,
  ScanResultRow,
} from "./api";
export {
  DEFAULT_ROLL_ADJUST,
  MAX_SCAN_CANDIDATES,
  MAX_SCAN_GRID_PARAMS,
  MAX_SCAN_GRID_VALUES,
  MAX_SCAN_SIGNAL_INTERVALS,
  PENDING_STAT_FIELDS,
  PENDING_STATS_TITLE,
  PENDING_STATS_TOOLTIP,
  ROLL_ADJUST_OPTIONS,
  SCAN_INTERVAL_OPTIONS,
  SLOW_EXECUTION_NOTICE,
  buildCandidatePreview,
  buildScanGrid,
  buildScanParamFields,
  buildScanPayload,
  intervalLabelFromMinutes,
  intervalMinutes,
  isSlowExecution,
  normalizeRollAdjust,
  normalizeSignalIntervals,
  parseScanGridLenient,
  parseScanValues,
  pendingStatEntries,
  pendingStatRows,
  rollAdjustLabel,
  rollAdjustNotApplicableText,
  scanGridCombinationCount,
  scanDefaultGridValues,
  scanParamDefaults,
  slowExecutionNotice,
  validateScanGridValues,
  validateScanIntervals,
  validateScanParams,
} from "./scan";
export type {
  CandidatePreview,
  PendingStatEntry,
  PendingStatField,
  PendingStatRow,
  RollAdjustOption,
  ScanGridRow,
  ScanParamField,
  ScanPayloadInput,
} from "./scan";
export { LEGACY_META_TEXT, LEGACY_ROLL_NOTE, buildReportMeta } from "./reportMeta";
export type {
  BuildReportMetaOptions,
  ReportMeta,
  ReportRollMeta,
  ReportTimeframeMeta,
} from "./reportMeta";
