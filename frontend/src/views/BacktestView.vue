/** 回测工作台（S-09 / W12-C1）：列表 / 详情分离、schema 参数表单、分页成交、K 线买卖点。
 *
 *  关键约束：
 *  - `/backtest` 只渲染任务列表；`/backtest/:runId` 为详情路由（props 驱动同一组件），
 *    列表点击 push 详情、详情页可返回列表，避免复制加载/轮询/图表逻辑；
 *  - 列表默认 `scope=mine`（admin 也不混显他人，C16）；admin 可切“全部/指定用户”；
 *  - 例行轮询（2.5s）静默：不置 loading、不抢焦点；首次/手动刷新才显示 spinner；
 *  - 详情异步加载使用序号丢弃旧响应（F-85）；分页成交走 C17，K 线标记用报告全量成交；
 *  - 成交行可点击：切 K 线 Tab、按成交品种加载并定位视窗；成交早于 bar 范围时定位最近
 *    首根并提示（locateTradeBar），标记仍只画在真实 bar 上；
 *  - 新建弹窗 620 单列，品种用适当性分组树（50 万/10 万门槛 + 散户可做 + 数据不足，
 *    散户组高/中评级默认选，B7/R-21），参数按版本 schema 渲染表单（禁止手写 JSON）；
 *    错误显示在弹窗内（V20）。
 *  - R-11.3：新建可选起止日期（YYYY-MM-DD，含起止），逆序阻止提交并中文提示；
 *    列表/详情只展示后端实际 `start_date/end_date` 的完整日期，缺失 `--`；
 *  - R-11.5（Q12=A）：详情顶部摘要条只保留总收益/回撤/夏普/胜率/交易数一行主指标，
 *    换月等次要信息收进 tooltip；原 6 张指标卡保留（`.metric` 结构与数量不变）。
 */
<script setup lang="ts">
import { computed, h, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { useRouter } from "vue-router";
import * as echarts from "echarts";
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NCollapse,
  NCollapseItem,
  NDatePicker,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NPagination,
  NSelect,
  NSpace,
  NSpin,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
  NTooltip,
  NTreeSelect,
  useMessage,
} from "naive-ui";
import type { SelectOption, TreeSelectOption } from "naive-ui";
import {
  backtestApi,
  type BacktestCost,
  type BacktestReport,
  type BacktestRunQuery,
  type BacktestRunSummary,
  type BacktestTrade,
  type EquityPoint,
  type ScanResult,
} from "../api/backtest";
import {
  marketApi,
  type BarRow,
  type InstrumentItem,
  type LiquidityMeta,
  type RetailGrade,
} from "../api/market";
import { ApiAbortError } from "../api/client";
import { strategiesApi, type StrategyBrief, type StrategyDetail, type StrategyVersion } from "../api/strategies";
import { usersApi, type UserView } from "../api/users";
import { backtestStatusLabel } from "../lib/status_text";
import { errorText } from "../lib/errors";
import { defaultStrategyId } from "../lib/strategy_display";
import {
  buildInstrumentTree,
  buildLiquidityNotice,
  defaultLiquiditySymbols,
  symbolsFromTreeKeys,
  treeKeysFromSymbols,
  type InstrumentTreeNode,
} from "../lib/instrumentGroups";
import {
  buildParamFields,
  buildParamValues,
  validateParamValues,
  type ParamField,
} from "../lib/paramsSchema";
import {
  BUILTIN_SCAN_PARAM_FIELDS,
  buildScanPayload,
  builtinScanParamDefaults,
  type ScanGridRow,
} from "../lib/backtest_scan";
import { alignTradeTsToBar, locateTradeBar, tradeMarkerLabel } from "../lib/trade_markers";
import { localReceiveTime } from "../lib/time_display";
import { formatRunRange, validateDateRange } from "../lib/backtest_display";
import KLineChart from "../components/KLineChart.vue";
import BacktestTimeline from "../components/BacktestTimeline.vue";
import type { StrategyStateEvent } from "../api/strategies";
import { useAuthStore } from "../stores/auth";
import { useThemeStore } from "../stores/theme";

/** 列表/详情共用同一组件：`/backtest` 为列表页，`/backtest/:runId` 为详情页
 *  （路由 props 驱动）。这样加载、轮询、导出、K 线等业务逻辑只保留一份。 */
const props = defineProps<{ runId?: string }>();
const router = useRouter();
const detailMode = computed(() => Boolean(props.runId));

const message = useMessage();
const auth = useAuthStore();
const theme = useThemeStore();
const isAdmin = computed(() => auth.user?.role === "admin");

/* ---------------- 列表 ---------------- */

const runs = ref<BacktestRunSummary[]>([]);
const loading = ref(false);
const listError = ref<string | null>(null);
const scope = ref<string>("mine");
const adminUsers = ref<UserView[]>([]);
const ownerId = ref<number | null>(null);
/** 当前详情由路由参数唯一决定，避免 ref 与 URL 两个真相源。 */
const selectedRunId = computed(() => props.runId ?? null);
let _listSeq = 0;
let _detailSeq = 0;

const scopeOptions = [
  { label: "我的", value: "mine" },
  { label: "全部", value: "all" },
  { label: "指定用户", value: "owner" },
];

const ownerOptions = computed(() =>
  adminUsers.value.map((item) => ({ label: item.username, value: item.id })),
);

function _runsQuery(): BacktestRunQuery {
  if (isAdmin.value) {
    if (scope.value === "all") return { limit: 50, scope: "all" };
    if (scope.value === "owner" && ownerId.value !== null) {
      return { limit: 50, owner_id: ownerId.value };
    }
  }
  // 普通用户强制 mine；admin 默认 mine（C16）
  return { limit: 50, scope: "mine" };
}

async function refreshRuns(options: { silent?: boolean } = {}) {
  const seq = ++_listSeq;
  if (!options.silent) loading.value = true;
  try {
    const resp = await backtestApi.runs(_runsQuery());
    if (seq !== _listSeq) return;
    runs.value = resp.runs;
    listError.value = null;
  } catch (e) {
    if (seq !== _listSeq) return;
    // 轮询失败且已有数据时不打断用户；首载/手动刷新失败要显式提示
    if (!options.silent || runs.value.length === 0) {
      listError.value = errorText(e);
    }
  } finally {
    if (seq === _listSeq && !options.silent) loading.value = false;
  }
}

async function loadAdminUsers() {
  if (!isAdmin.value || adminUsers.value.length > 0) return;
  try {
    adminUsers.value = (await usersApi.list()).users;
  } catch {
    adminUsers.value = [];
  }
}

async function onScopeChange(next: string | number | null) {
  const value = String(next ?? "mine");
  if (!["mine", "all", "owner"].includes(value)) return;
  scope.value = value;
  if (value === "owner") {
    await loadAdminUsers();
    if (ownerId.value === null) ownerId.value = adminUsers.value[0]?.id ?? null;
  }
  if (value !== "owner") ownerId.value = null;
  runs.value = [];
  await refreshRuns();
}

async function onOwnerChange(next: number | string | null) {
  ownerId.value = typeof next === "number" ? next : next === null ? null : Number(next) || null;
  runs.value = [];
  await refreshRuns();
}

/* ---------------- 详情 ---------------- */

const run = ref<BacktestRunSummary | null>(null);
const report = ref<BacktestReport | null>(null);
/** 报告全量成交：仅用于 K 线买卖点标注 + 导出（列表分页展示走 C17）。 */
const allTrades = ref<BacktestTrade[]>([]);
const equity = ref<EquityPoint[]>([]);
const bars = ref<BarRow[]>([]);
const chartSymbol = ref("");
const chartInterval = ref("day");
const detailLoading = ref(false);
const detailError = ref<string | null>(null);
const detailTab = ref("trades");
const chartLoading = ref(false);
const chartError = ref<string | null>(null);
/** 成交行点击后要定位的成交（品种 + 时间）；只在当前图表品种一致时生效。 */
const tradeFocus = ref<{ symbol: string; ts: string } | null>(null);
let _chartSeq = 0;

const tradePage = ref(1);
const tradePageSize = ref(200);
const tradeTotal = ref(0);
const tradeItems = ref<BacktestTrade[]>([]);
const tradesLoading = ref(false);
const tradesError = ref<string | null>(null);
let _tradeSeq = 0;

const cancelTarget = ref<BacktestRunSummary | null>(null);
const cancelOpen = ref(false);
const cancelling = ref(false);

const compareIds = ref<string[]>([]);
const compareOpen = ref(false);
const compareLoading = ref(false);
const compareError = ref<string | null>(null);
const compareReports = ref<{ run: BacktestRunSummary; report: BacktestReport | null }[]>([]);

const scanOpen = ref(false);
const scanLoading = ref(false);
const scanError = ref<string | null>(null);
const scanResults = ref<ScanResult[]>([]);
const scanGrid = ref<Record<string, string[]>>({});
/** 参数扫描在途请求：同步长计算可取消等待（U-07），不改变后端任务语义。 */
let _scanController: AbortController | null = null;
interface ScanFormState {
  symbolKeys: string[];
  /** R-11.9：本轮扫描只有单信号周期；多信号周期留 B8，不在前端伪装。
   *  后端扫描不读执行周期，故表单不设该控件（避免假控件）。 */
  signalInterval: string;
  paramValues: Record<string, number | null>;
  gridRows: ScanGridRow[];
  capital: string;
  riskPct: string;
  stopMultiplier: string;
  startDate: string | null;
  endDate: string | null;
}
const scanForm = reactive<ScanFormState>({
  symbolKeys: [],
  signalInterval: "day",
  paramValues: builtinScanParamDefaults(null),
  gridRows: [{ key: "fast_window", values: "5, 10, 20" }],
  capital: "1000000",
  riskPct: "0.01",
  stopMultiplier: "2",
  startDate: null,
  endDate: null,
});
const scanDateError = computed(() => validateDateRange(scanForm.startDate, scanForm.endDate));

const equityDom = ref<HTMLDivElement | null>(null);
let equityChart: echarts.ECharts | null = null;
let pollTimer: number | null = null;

function strategyLabel(item: BacktestRunSummary | null): string {
  if (!item) return "-";
  if (item.strategy_name) return item.strategy_name;
  if (item.strategy_id && item.strategy_id !== "TREND_ATR") return item.strategy_id;
  return "内置趋势策略";
}

const selectedMeta = computed(() => {
  const cfg = report.value?.config ?? {};
  return {
    strategyName: String(cfg.strategy_name ?? cfg.strategy_type ?? "-"),
    signalIntervals: (cfg.signal_intervals as string[] | undefined) ?? [],
    executionInterval: String(cfg.execution_interval ?? "-"),
    rollCount: Number(cfg.roll_count ?? 0),
    rollVerified: Number(cfg.roll_verified ?? 0),
    rollUnverified: Number(cfg.roll_unverified ?? 0),
    rollTqsdk: Number(cfg.roll_tqsdk ?? 0),
    rollMappingExceptions: Number(cfg.roll_mapping_exceptions ?? 0),
    rollAdjust: String(cfg.roll_adjust ?? "-"),
  };
});

/* ---------------- 成本披露（Wave RC-C2 / W-RC-C15） ---------------- */

/** 报告成本块：设计 §7 为 `report.cost`，后端当前落 `config.cost`；前端兼容两者并优先
 *  `report.cost`。旧任务（B2 之前）两者都没有，不能按 0 展示。 */
const costReport = computed<BacktestCost | null>(
  () => report.value?.cost ?? report.value?.config.cost ?? null,
);

function costMissing(value: unknown): boolean {
  return value === null || value === undefined || value === "" || value === "NOT_APPLICABLE";
}

/** 成本字段：缺失/未记录统一“不适用”，不把缺字段渲染成 0。 */
function costValue(value: string | number | null | undefined, digits = 2): string {
  if (costMissing(value)) return "不适用";
  return fmtNum(value as string | number, digits);
}

/** 成本金额统一带“元”，与配置页费率金额口径一致；缺失仍为“不适用”。 */
function costMoneyText(value: string | number | null | undefined, digits = 2): string {
  if (costMissing(value)) return "不适用";
  return `${fmtNum(value as string | number, digits)} 元`;
}

/** 券商每手加收：配置页写作“X 元/手”，缺失不拼出“不适用 元/手”。 */
function brokerPerLotText(value: string | null | undefined): string {
  return costMissing(value) ? "不适用" : `${costValue(value)} 元/手`;
}

function costPct(value: string | number | null | undefined): string {
  if (costMissing(value)) return "不适用";
  return `${fmtNum(value as string | number, 2)}%`;
}

function commissionModeLabel(mode: string | null | undefined): string {
  switch (mode) {
    case "PER_LOT":
      return "按手";
    case "BY_NOTIONAL":
      return "按成交额";
    case "PER_LOT_PLUS_NOTIONAL":
      return "按手 + 按额";
    default:
      // 未知枚举（如历史遗留值）不得直接回显英文；统一为“口径未记录”。
      return costMissing(mode) ? "不适用" : "口径未记录";
  }
}

function slippageModeLabel(mode: string | null | undefined): string {
  switch (mode) {
    case "NONE":
      return "无滑点";
    case "TICKS":
      return "按跳";
    case "BPS":
      return "按 bps";
    default:
      return costMissing(mode) ? "不适用" : "口径未记录";
  }
}

/** 滑点口径 + 合计；旧后端可能只给 mode 或只给 total，缺哪项就标不适用。 */
function slippageSummary(cost: BacktestCost | null): string {
  if (!cost) return "不适用";
  const mode = slippageModeLabel(cost.slippage_mode);
  const total = costMoneyText(cost.slippage_total, 2);
  return `${mode} · ${total}`;
}

/** 与 CostProfilesView 同一口径：基准未校准 / 已校准，不让用户误读为实盘同源。 */
function costCalibrationText(source: string | null | undefined): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "基准未校准";
    case "BROKER_SETTLEMENT":
      return "已校准";
    case "EXCHANGE_RULE":
      // 与配置页 calibrationText 同一短语，跨页不出现两种叫法。
      return "规则";
    case "MANUAL":
      return "手工";
    default:
      return "来源未记录";
  }
}

/** 来源中文名，与配置页 sourceText 一一对应；未知来源不再回显枚举。 */
function costSourceText(source: string | null | undefined): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "交易所基准";
    case "EXCHANGE_RULE":
      return "交易所规则";
    case "BROKER_SETTLEMENT":
      return "券商结算单";
    case "MANUAL":
      return "手工录入";
    default:
      return "来源未记录";
  }
}

function costCalibrationTone(source: string | null | undefined): "default" | "success" | "warning" | "info" {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "warning";
    case "BROKER_SETTLEMENT":
      return "success";
    case "EXCHANGE_RULE":
      return "info";
    default:
      return "default";
  }
}

/** 手续费明细展开状态；key 与成交行 v-for key 一致，避免分页后串行。 */
const expandedFeeRows = ref<Record<string, boolean>>({});

function tradeRowKey(trade: BacktestTrade, index: number): string {
  return `${trade.ts}-${index}`;
}

function toggleFeeDetail(key: string): void {
  expandedFeeRows.value = {
    ...expandedFeeRows.value,
    [key]: !expandedFeeRows.value[key],
  };
}

function closeBucketLabel(trade: BacktestTrade): string {
  if (trade.offset === "OPEN") return "开仓";
  const bucket = trade.fee_detail?.close_bucket;
  if (bucket === "TODAY") return "平今";
  if (bucket === "YESTERDAY") return "平昨";
  return "不适用";
}

/** 费用构成行：缺失项显示“不适用”，与成本块一致；无 fee_detail 时返回 null（不可展开）。 */
function feeDetailRows(trade: BacktestTrade): { label: string; value: string }[] | null {
  const detail = trade.fee_detail;
  if (!detail) return null;
  const brokerRate = detail.broker_rate;
  const minFee = detail.min_commission_per_order;
  const rows = [
    { label: "计费模式", value: commissionModeLabel(detail.commission_mode) },
    { label: "交易所标准", value: costMoneyText(detail.exchange_fee) },
    { label: "每手加收", value: brokerPerLotText(detail.broker_per_lot_fee) },
    { label: "今昨桶", value: closeBucketLabel(trade) },
  ];
  if (!costMissing(brokerRate)) {
    rows.push({ label: "按额加收", value: `${fmtNum(Number(brokerRate) * 100, 4)}%` });
  }
  if (!costMissing(minFee)) {
    const applied = detail.min_applied === true ? "（已触发）" : "";
    rows.push({ label: "单笔最低", value: `${costMoneyText(minFee)}${applied}` });
  } else {
    rows.push({ label: "单笔最低", value: "不适用" });
  }
  return rows;
}

const symbols = computed(() => {
  const universe = run.value?.universe ?? [];
  return universe.length ? universe : ["rb"];
});

/** 图表实际显示品种：历史任务 universe 为空时 chartSymbol 可能尚未赋值，
 *  必须回退到当前显示的 symbols[0]。否则标记过滤条件为空，所有品种成交都会
 *  混画到同一张图（图表本身也按 symbols[0] 渲染）。 */
const activeChartSymbol = computed(() => chartSymbol.value || symbols.value[0] || "");

const isBuiltinRun = computed(() => run.value?.strategy_id === "TREND_ATR");
const isRunning = (item: BacktestRunSummary | null): boolean =>
  item !== null && ["PENDING", "RUNNING"].includes(item.status);

function reportMetric(key: string): string | number | null {
  const value = report.value?.metrics?.[key];
  return value === undefined ? null : value;
}

const compareRows = computed(() => {
  const rows = compareReports.value;
  const val = (item: BacktestReport | null, key: string) => {
    if (!item) return "-";
    const value = item.metrics[key];
    return value === undefined || value === null ? "-" : String(value);
  };
  const metricRow = (label: string, key: string, suffix = "") => ({
    label,
    values: rows.map((row) => (reportValueMissing(row.report, key) ? "-" : `${val(row.report, key)}${suffix}`)),
  });
  return [
    metricRow("总收益", "total_return_pct", "%"),
    metricRow("最大回撤", "max_drawdown_pct", "%"),
    metricRow("夏普", "sharpe"),
    metricRow("胜率", "win_rate_pct", "%"),
    metricRow("交易数", "trade_count"),
    {
      label: "换月 verified / unverified",
      values: rows.map((row) => {
        const cfg = row.report?.config;
        return cfg ? `${cfg.roll_verified ?? 0} / ${cfg.roll_unverified ?? 0}` : "-";
      }),
    },
  ];
});

function reportValueMissing(item: BacktestReport | null, key: string): boolean {
  return !item || item.metrics[key] === undefined || item.metrics[key] === null;
}

const statusType = (status: string): "default" | "success" | "warning" | "error" | "info" => {
  if (status === "SUCCEEDED") return "success";
  if (status === "RUNNING" || status === "PENDING") return "warning";
  if (status === "FAILED") return "error";
  return "default";
};

function fmtTime(value: string | null | undefined): string {
  return value ? localReceiveTime(value) : "-";
}

function fmtNum(value: string | number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || value === "") return "-";
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString("zh-CN", { maximumFractionDigits: digits }) : String(value);
}

function metricClass(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "";
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "";
  return n > 0 ? "text-up" : "text-down";
}

function offsetLabel(offset: string): string {
  if (offset === "OPEN") return "开仓";
  if (offset === "CLOSE") return "平仓";
  if (offset === "CLOSE_TODAY") return "平今";
  if (offset === "CLOSE_YESTERDAY") return "平昨";
  return offset;
}

function sideLabel(direction: string): string {
  return direction === "LONG" ? "多" : direction === "SHORT" ? "空" : direction;
}

function intervalFromMinutes(minutes: number): string {
  if (minutes === 1440) return "day";
  if (minutes === 240) return "4h";
  if (minutes === 60) return "60m";
  return `${minutes}m`;
}

/* ---------------- 选择 / 取消 ---------------- */

/** 列表点击：路由 push 详情页；已在当前详情时再点 = 原地重试详情。 */
function openRun(runId: string) {
  if (props.runId === runId) {
    void loadDetail();
    return;
  }
  void router.push({ name: "backtest-detail", params: { runId } });
}

function backToList() {
  void router.push({ name: "backtest" });
}

/** 顶部刷新：列表与当前详情一起重载；仅手动触发，轮询仍走静默路径。 */
async function manualRefresh() {
  await refreshRuns();
  if (selectedRunId.value) await loadDetail();
}

function clearDetail() {
  _detailSeq += 1;
  _tradeSeq += 1;
  _chartSeq += 1;
  run.value = null;
  report.value = null;
  allTrades.value = [];
  equity.value = [];
  bars.value = [];
  tradeItems.value = [];
  tradeTotal.value = 0;
  tradeFocus.value = null;
  detailError.value = null;
  chartError.value = null;
  tradesError.value = null;
}

function askCancel(item: BacktestRunSummary) {
  cancelTarget.value = item;
  cancelOpen.value = true;
}

function closeCancel() {
  if (cancelling.value) return;
  cancelOpen.value = false;
  cancelTarget.value = null;
}

async function confirmCancel() {
  const target = cancelTarget.value;
  if (!target || cancelling.value) return;
  cancelling.value = true;
  try {
    await backtestApi.cancel(target.run_id);
    message.success("已提交取消，任务将在检查点停止");
    cancelOpen.value = false;
    cancelTarget.value = null;
    await refreshRuns();
    if (selectedRunId.value === target.run_id) await loadDetail();
  } catch (e) {
    cancelOpen.value = false;
    message.error(errorText(e));
  } finally {
    cancelling.value = false;
  }
}

/* ---------------- 详情加载 ---------------- */

async function loadDetail() {
  const runId = selectedRunId.value;
  if (!runId) return;
  const seq = ++_detailSeq;
  detailLoading.value = true;
  detailError.value = null;
  chartError.value = null;
  // 重载当前任务/手动刷新不重置分页（切换任务时 selectRun 已重置到第 1 页）。
  const page = Math.max(1, tradePage.value);
  const offset = (page - 1) * tradePageSize.value;
  try {
    const runResp = await backtestApi.run(runId);
    if (seq !== _detailSeq) return;
    run.value = runResp;

    // 报告/分页/权益并发；单点失败不拖垮整页（F-27）
    const [reportResult, tradesResult, equityResult] = await Promise.allSettled([
      backtestApi.report(runId),
      backtestApi.trades(runId, offset, tradePageSize.value),
      backtestApi.equity(runId, 2000),
    ]);
    if (seq !== _detailSeq) return;

    if (reportResult.status === "fulfilled") {
      report.value = reportResult.value.report;
      allTrades.value = reportResult.value.trades;
    } else {
      report.value = null;
      allTrades.value = [];
      detailError.value = errorText(reportResult.reason, "回测报告加载失败");
    }
    if (tradesResult.status === "fulfilled") {
      tradeItems.value = tradesResult.value.trades;
      tradeTotal.value = tradesResult.value.total;
      tradesError.value = null;
    } else {
      tradeItems.value = [];
      tradeTotal.value = 0;
      tradesError.value = errorText(tradesResult.reason, "交易明细加载失败");
    }
    if (equityResult.status === "fulfilled") {
      equity.value = equityResult.value.points;
    } else {
      equity.value = [];
    }

    const universe = runResp.universe ?? [];
    if (universe.length && !universe.includes(chartSymbol.value)) {
      chartSymbol.value = universe[0];
    } else if (!universe.length && !chartSymbol.value) {
      // 历史任务无 universe：图表/标记按 symbols[0] 回退，下拉也同步选中，
      // 避免图表已画 rb 而下拉仍为空。
      chartSymbol.value = symbols.value[0] ?? "";
    }
    await nextTick();
    drawEquity();
    if (detailTab.value === "chart") await loadChart();
  } catch (e) {
    if (seq !== _detailSeq) return;
    detailError.value = errorText(e, "回测详情加载失败");
  } finally {
    if (seq === _detailSeq) detailLoading.value = false;
  }
}

async function loadTradePage(page: number) {
  const runId = selectedRunId.value;
  if (!runId) return;
  const seq = ++_tradeSeq;
  tradesLoading.value = true;
  tradesError.value = null;
  const offset = Math.max(0, (page - 1) * tradePageSize.value);
  try {
    const resp = await backtestApi.trades(runId, offset, tradePageSize.value);
    if (seq !== _tradeSeq) return;
    tradeItems.value = resp.trades;
    tradeTotal.value = resp.total;
  } catch (e) {
    if (seq !== _tradeSeq) return;
    tradesError.value = errorText(e, "交易明细加载失败");
  } finally {
    if (seq === _tradeSeq) tradesLoading.value = false;
  }
}

function onTradePageSize(next: number) {
  tradePageSize.value = next;
  tradePage.value = 1;
  void loadTradePage(1);
}

async function onTabChange(next: string | number) {
  detailTab.value = String(next);
  if (detailTab.value === "chart" && bars.value.length === 0) await loadChart();
}

const chartIntervalOptions = [
  { label: "日线", value: "day" },
  { label: "4h", value: "4h" },
  { label: "60m", value: "60m" },
  { label: "30m", value: "30m" },
  { label: "15m", value: "15m" },
  { label: "5m", value: "5m" },
  { label: "3m", value: "3m" },
  { label: "1m", value: "1m" },
];

/** 状态时间线条目 → 切 K 线 tab 并按品种/周期定位（信号用 bar 闭合时间）。 */
async function locateTimelineEvent(event: StrategyStateEvent) {
  if (!event.symbol) return;
  const ts = event.bar_close_ts ?? event.ts;
  if (!ts) return;
  const timeframe = event.timeframe ?? "";
  const intervalChanged =
    Boolean(timeframe) && chartIntervalOptions.some((item) => item.value === timeframe);
  if (intervalChanged) chartInterval.value = timeframe;
  const symbolChanged = chartSymbol.value !== event.symbol;
  chartSymbol.value = event.symbol;
  tradeFocus.value = { symbol: event.symbol, ts };
  detailTab.value = "chart";
  if (symbolChanged || intervalChanged || bars.value.length === 0) {
    bars.value = [];
    await loadChart();
  }
}

/** 下拉选项以 universe 为准；点击成交时若品种不在 universe（脏数据/历史任务）也要能显示。 */
const chartSymbolOptions = computed(() => {
  const list = [...symbols.value];
  if (chartSymbol.value && !list.includes(chartSymbol.value)) list.push(chartSymbol.value);
  return list.map((value) => ({ label: value, value }));
});

async function loadChart() {
  const symbol = activeChartSymbol.value;
  if (!symbol) return;
  const seq = ++_chartSeq;
  chartLoading.value = true;
  chartError.value = null;
  try {
    const resp = await marketApi.bars(symbol, chartInterval.value, 5000);
    if (seq !== _chartSeq) return;
    bars.value = resp.bars;
  } catch (e) {
    if (seq !== _chartSeq) return;
    bars.value = [];
    chartError.value = errorText(e, "K 线加载失败");
  } finally {
    if (seq === _chartSeq) chartLoading.value = false;
  }
}

/** 手动切换品种：清除成交定位，回到按当前品种首个买卖点定位。 */
function onChartSymbolChange(value: string | number | null) {
  chartSymbol.value = typeof value === "string" ? value : String(value ?? "");
  tradeFocus.value = null;
  void loadChart();
}

function onChartIntervalChange(value: string | number | null) {
  chartInterval.value = typeof value === "string" ? value : String(value ?? "day");
  void loadChart();
}

/** 成交行点击：切到 K 线 Tab，按成交的品种加载并定位到该成交附近。 */
async function openTradeOnChart(trade: BacktestTrade) {
  const symbolChanged = chartSymbol.value !== trade.symbol;
  tradeFocus.value = { symbol: trade.symbol, ts: trade.ts };
  chartSymbol.value = trade.symbol;
  detailTab.value = "chart";
  if (symbolChanged || bars.value.length === 0) {
    // 旧品种 bars 不能继续显示在新品种标题下；清空后由 spinner 占位。
    bars.value = [];
    await loadChart();
  }
}

const rollEvents = computed(() => report.value?.config.roll_events ?? []);

/** 换月事件成本列：缺失 / NOT_APPLICABLE 显示“不适用”（成本模型未接入，不填 0 冒充）。 */
function rollCostCell(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "" || value === "NOT_APPLICABLE") {
    return "不适用";
  }
  return `${fmtNum(value, 2)} 元`;
}

function rollSourceLabel(event: { source?: string; mapping_override?: string }): string {
  if (event.mapping_override) return "mapping 例外";
  if (event.source === "tqsdk") return "tqsdk 边界价";
  return "TDX";
}

function rollSourceType(event: { source?: string; mapping_override?: string }): "default" | "warning" | "info" {
  if (event.mapping_override) return "warning";
  if (event.source === "tqsdk") return "info";
  return "default";
}

/** 买卖点：复用 S-07 的 bar 对齐（夜盘/跨周期不会吸附错 bar），
 *  颜色由 KLineChart 的 tradeMarkerTone 决定（买红/卖绿/平灰/换月橙），
 *  文字统一白色；平多/平空由 label 区分。 */
const markers = computed(() => {
  // 必须用图表实际显示的品种过滤；空串会跳过过滤，导致多品种成交混画。
  const symbol = activeChartSymbol.value;
  const out: {
    ts: string;
    price: number | string;
    side: string;
    offset: string;
    label: string;
    contract: string;
    pnl: string | null;
    reason: string;
  }[] = [];
  for (const trade of allTrades.value) {
    if (symbol && trade.symbol !== symbol) continue;
    if (!trade.price) continue;
    const ts = alignTradeTsToBar(bars.value, trade.ts);
    if (ts === null) continue;
    out.push({
      ts,
      price: trade.price,
      side: trade.direction,
      offset: trade.offset,
      label: tradeMarkerLabel(trade.direction, trade.offset),
      contract: trade.contract,
      pnl: trade.pnl,
      reason: trade.offset === "OPEN" ? "开仓" : "平仓",
    });
  }
  for (const event of rollEvents.value) {
    if (symbol && event.symbol !== symbol) continue;
    const ts = alignTradeTsToBar(bars.value, event.ts);
    if (ts === null) continue;
    out.push({
      ts,
      price: event.old_price,
      side: "ROLL",
      offset: "ROLL",
      label: event.mapping_override ? "例" : event.source === "tqsdk" ? "T" : "换",
      contract: `${event.old_contract}->${event.new_contract}`,
      pnl: null,
      reason: `${rollSourceLabel(event)} 换月 ${event.old_contract} → ${event.new_contract}`,
    });
  }
  out.sort((a, b) => new Date(a.ts).getTime() - new Date(b.ts).getTime());
  return out;
});

const focusTs = computed(() => {
  if (bars.value.length === 0) return null;
  const focus = tradeFocus.value;
  // 点击成交后优先定位该成交：范围内对齐到不晚于成交时间的 bar；
  // 早于首根时定位最近的首根（locateTradeBar，不把标记钉到图内冒充）。
  if (focus && focus.symbol === activeChartSymbol.value) {
    return locateTradeBar(bars.value, focus.ts);
  }
  return markers.value[0]?.ts ?? null;
});

/** 所选成交早于当前 K 线范围时的提示：视窗已尽量定位到最近 bar。 */
const tradeRangeNotice = computed<string | null>(() => {
  const focus = tradeFocus.value;
  if (!focus || focus.symbol !== activeChartSymbol.value || bars.value.length === 0) return null;
  if (!Number.isFinite(Date.parse(focus.ts))) return null;
  if (alignTradeTsToBar(bars.value, focus.ts) !== null) return null;
  return `所选成交时间 ${fmtTime(focus.ts)} 早于当前 K 线范围（最早 ${fmtTime(bars.value[0].ts)}），已定位到最近一根 bar；可切换更长周期查看。`;
});

/* ---------------- 权益曲线 ---------------- */

/** 读取主题 CSS 变量（styles/theme.css 是唯一颜色真相源；拿不到时用暗色兜底）。 */
function _cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

/** 坐标轴/网格/线/提示框颜色全部来自主题变量，亮暗切换时随 data-theme 重绘（V24）。 */
function _equityColors() {
  return {
    axis: _cssVar("--text-tertiary", "#8a8f99"),
    border: _cssVar("--border", "#232a35"),
    line: _cssVar("--accent", "#4c9aff"),
    area: _cssVar("--accent-soft", "rgba(76,154,255,0.12)"),
    tooltipBg: _cssVar("--bg-surface-2", "#1d2430"),
    tooltipBorder: _cssVar("--border", "#2a3441"),
    tooltipText: _cssVar("--text-primary", "#e8ebf0"),
  };
}

function drawEquity() {
  if (!equityDom.value) return;
  if (!equityChart || equityChart.getDom() !== equityDom.value) {
    equityChart?.dispose();
    equityChart = echarts.init(equityDom.value);
  }
  const colors = _equityColors();
  const points = equity.value.map((p) => [new Date(p.ts).getTime(), Number(p.equity)]);
  equityChart.setOption(
    {
      backgroundColor: "transparent",
      grid: { left: 64, right: 18, top: 20, bottom: 30 },
      tooltip: {
        trigger: "axis",
        backgroundColor: colors.tooltipBg,
        borderColor: colors.tooltipBorder,
        textStyle: { color: colors.tooltipText, fontSize: 11 },
        axisPointer: { lineStyle: { color: colors.axis } },
        valueFormatter: (value: unknown) =>
          Number(value).toLocaleString("zh-CN", { maximumFractionDigits: 2 }),
      },
      xAxis: {
        type: "time",
        axisLabel: { color: colors.axis, fontSize: 10 },
        axisLine: { lineStyle: { color: colors.border } },
        splitLine: { show: false },
      },
      yAxis: {
        type: "value",
        scale: true,
        axisLabel: { color: colors.axis, fontSize: 10 },
        splitLine: { lineStyle: { color: colors.border, type: "dashed" } },
      },
      series: [
        {
          type: "line",
          showSymbol: false,
          data: points,
          lineStyle: { width: 1.5, color: colors.line },
          areaStyle: { color: colors.area },
        },
      ],
    },
    true,
  );
  equityChart.resize();
}

// 亮/暗主题切换：读取新 CSS 变量后整体重绘（V24；ECharts 不会自动响应变量变化）。
watch(() => theme.mode, async () => {
  await nextTick();
  drawEquity();
});

function resizeEquity() {
  equityChart?.resize();
}

/* ---------------- 对比 / 导出 / 扫描 ---------------- */

function toggleCompare(runId: string, checked: boolean) {
  if (checked) {
    if (compareIds.value.length >= 3) {
      message.warning("最多同时对比 3 个任务");
      return;
    }
    compareIds.value = [...compareIds.value, runId];
  } else {
    compareIds.value = compareIds.value.filter((id) => id !== runId);
  }
}

async function openCompare() {
  if (compareIds.value.length < 2) {
    message.warning("至少选择 2 个任务");
    return;
  }
  compareOpen.value = true;
  compareLoading.value = true;
  compareError.value = null;
  try {
    const rows: { run: BacktestRunSummary; report: BacktestReport | null }[] = [];
    const results = await Promise.allSettled(
      compareIds.value.map(async (runId) => {
        const summary = runs.value.find((item) => item.run_id === runId);
        if (!summary) return null;
        const resp = await backtestApi.report(runId);
        return { run: summary, report: resp.report };
      }),
    );
    for (const result of results) {
      if (result.status === "fulfilled" && result.value) rows.push(result.value);
    }
    compareReports.value = rows;
    if (rows.length < 2) compareError.value = "部分任务报告不可用，已跳过";
  } catch (e) {
    compareError.value = errorText(e, "对比加载失败");
  } finally {
    compareLoading.value = false;
  }
}

function download(filename: string, content: string, type: string) {
  const url = URL.createObjectURL(new Blob([content], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

function exportReport() {
  if (!run.value) return;
  download(
    `${run.value.run_id}.json`,
    JSON.stringify({ run: run.value, report: report.value, trades: allTrades.value, equity: equity.value }, null, 2),
    "application/json",
  );
}

function exportTradesCsv() {
  if (!run.value) return;
  // W-RC-C15：slippage_cost 只能追加在末尾，旧列顺序保持兼容（外部表格不失效）。
  const head = ["ts", "symbol", "contract", "direction", "offset", "quantity", "price", "commission", "pnl", "slippage_cost"];
  const quote = (value: string | null) => `"${String(value ?? "").replaceAll('"', '""')}"`;
  const lines = [head.join(",")];
  for (const trade of allTrades.value) {
    lines.push(head.map((key) => quote(String(trade[key as keyof BacktestTrade] ?? ""))).join(","));
  }
  download(`${run.value.run_id}-trades.csv`, `\uFEFF${lines.join("\n")}`, "text/csv;charset=utf-8");
}

function openScan() {
  // F-28：只对 admin 开放；普通用户不应看到入口（后端 POST /api/backtest/scan 仍以 403 兜底）。
  if (!isAdmin.value || !run.value || !isBuiltinRun.value) return;
  const cfg = report.value?.config ?? {};
  scanForm.symbolKeys = treeKeysFromSymbols(run.value.universe ?? []);
  scanForm.signalInterval = intervalFromMinutes(run.value.interval_minutes);
  scanForm.paramValues = builtinScanParamDefaults(cfg.params);
  scanForm.gridRows = [{ key: "fast_window", values: "5, 10, 20" }];
  scanForm.capital = String(cfg.initial_capital ?? "1000000");
  scanForm.riskPct = String(cfg.risk_per_trade_pct ?? "0.01");
  scanForm.stopMultiplier = String(cfg.stop_multiplier ?? "2");
  scanForm.startDate = null;
  scanForm.endDate = null;
  scanResults.value = [];
  scanGrid.value = {};
  scanError.value = null;
  scanOpen.value = true;
  // 品种树复用市场 instruments；未加载时打开弹窗即拉取，避免空白选择器。
  if (instruments.value.length === 0 && !instrumentsLoading.value) void loadInstruments();
}

function selectAllScanSymbols() {
  scanForm.symbolKeys = treeKeysFromSymbols(instruments.value.map((item) => item.symbol));
}

function clearScanSymbols() {
  scanForm.symbolKeys = [];
}

function scanParamValue(key: string): number | null {
  const value = scanForm.paramValues[key];
  return value === undefined ? null : value;
}

function setScanParam(key: string, value: number | null) {
  scanForm.paramValues = { ...scanForm.paramValues, [key]: value };
}

/** 参数名下拉排除其他行已选参数，避免出现重复网格。 */
function scanGridKeyOptions(rowIndex: number): SelectOption[] {
  const used = scanForm.gridRows
    .filter((_, index) => index !== rowIndex)
    .map((row) => row.key)
    .filter(Boolean);
  return BUILTIN_SCAN_PARAM_FIELDS.filter((field) => !used.includes(field.key)).map(
    (field) => ({ label: field.label, value: field.key }),
  );
}

function addScanGridRow() {
  if (scanForm.gridRows.length >= 2) return;
  const used = scanForm.gridRows.map((row) => row.key);
  const next =
    BUILTIN_SCAN_PARAM_FIELDS.find((field) => !used.includes(field.key)) ??
    BUILTIN_SCAN_PARAM_FIELDS[0];
  scanForm.gridRows = [...scanForm.gridRows, { key: next?.key ?? "", values: "" }];
}

function removeScanGridRow(index: number) {
  scanForm.gridRows = scanForm.gridRows.filter((_, rowIndex) => rowIndex !== index);
}

function setScanGridKey(index: number, value: string | number | null) {
  const row = scanForm.gridRows[index];
  if (row) row.key = value === null ? "" : String(value);
}

function setScanGridValues(index: number, value: string) {
  const row = scanForm.gridRows[index];
  if (row) row.values = value;
}

function onScanStartDateChange(value: string | [string, string] | null) {
  scanForm.startDate = Array.isArray(value) ? (value[0] ?? null) : value;
}

function onScanEndDateChange(value: string | [string, string] | null) {
  scanForm.endDate = Array.isArray(value) ? (value[0] ?? null) : value;
}

async function submitScan() {
  if (scanLoading.value) return;
  scanError.value = null;
  const built = buildScanPayload({
    symbols: symbolsFromTreeKeys(scanForm.symbolKeys),
    signalInterval: scanForm.signalInterval,
    params: scanForm.paramValues,
    gridRows: scanForm.gridRows,
    capital: scanForm.capital,
    riskPct: scanForm.riskPct,
    stopMultiplier: scanForm.stopMultiplier,
    startDate: scanForm.startDate,
    endDate: scanForm.endDate,
  });
  if (built.error || !built.payload) {
    scanError.value = built.error ?? "扫描参数无效";
    return;
  }
  let controller: AbortController | null = null;
  try {
    scanLoading.value = true;
    controller = new AbortController();
    _scanController = controller;
    const result = await backtestApi.scan(built.payload, controller.signal);
    scanGrid.value = result.grid;
    scanResults.value = result.results;
    message.success(`扫描完成：${result.results.length} 组参数`);
  } catch (e) {
    if (e instanceof ApiAbortError) {
      // 取消只停止前端等待：同步扫描可能仍在后端计算，结果不再回填本弹窗。
      message.info("已取消等待参数扫描；后端可能仍在计算");
    } else {
      scanError.value = errorText(e, "参数扫描失败");
    }
  } finally {
    if (_scanController === controller) {
      _scanController = null;
      scanLoading.value = false;
    }
  }
}

/** U-07：取消在途参数扫描（放弃等待，不改变提交/任务语义）。 */
function cancelScan() {
  _scanController?.abort();
}

/** 关闭弹窗时同步取消在途扫描，避免关闭后仍等长请求。 */
function closeScan() {
  cancelScan();
  scanOpen.value = false;
}

function onScanShow(value: boolean) {
  if (!value) cancelScan();
}

/* ---------------- 新建回测 ---------------- */

const createOpen = ref(false);
const creating = ref(false);
const createError = ref<string | null>(null);
const strategies = ref<StrategyBrief[]>([]);
const strategiesLoading = ref(false);
let _strategiesSeq = 0;
const strategiesError = ref<string | null>(null);
const strategyDetail = ref<StrategyDetail | null>(null);
/** F-101：新建弹窗快速切换策略时，旧策略详情/版本响应不得覆盖新选择。 */
let _strategyDetailSeq = 0;
const instruments = ref<InstrumentItem[]>([]);
const instrumentsLoading = ref(false);
const instrumentsError = ref<string | null>(null);
/** B7：流动性元信息（旧后端缺省 null）；stale 时提示手动选择。 */
const liquidityMeta = ref<LiquidityMeta | null>(null);
const liquidityNotice = computed(() => buildLiquidityNotice(liquidityMeta.value));
const instrumentTree = computed<TreeSelectOption[]>(
  () =>
    buildInstrumentTree(instruments.value, liquidityMeta.value) as unknown as TreeSelectOption[],
);

/** 散户评级徽标配色：高=成功、中=警告、低=默认；UNKNOWN 不出徽标。 */
function _gradeTagType(grade: RetailGrade): "success" | "warning" | "default" {
  if (grade === "HIGH") return "success";
  if (grade === "MEDIUM") return "warning";
  return "default";
}

/**
 * 品种树叶子渲染：分组标题原样；散户组叶子追加高/中/低徽标。
 * tooltip 用原生 `title`（中文原因），避免 n-tree-select 浮层被弹窗遮挡。
 */
function renderInstrumentLabel({ option }: { option: TreeSelectOption }) {
  const node = option as unknown as InstrumentTreeNode;
  const label = node.hint ? h("span", { title: node.hint }, node.label) : node.label;
  if (!node.grade || node.grade === "UNKNOWN") return label;
  return h("span", { class: "instrument-label" }, [
    label,
    h(
      NTag,
      { size: "tiny", bordered: false, type: _gradeTagType(node.grade) },
      { default: () => node.gradeLabel },
    ),
  ]);
}

const createForm = reactive({
  strategyId: "",
  version: null as number | null,
  symbolKeys: [] as string[],
  signalIntervals: ["15m", "60m"] as string[],
  executionInterval: "1m",
  capital: "1000000",
  riskPct: "0.01",
  stopMultiplier: "2",
  paramValues: {} as Record<string, unknown>,
  /** R-11.3：YYYY-MM-DD（NDatePicker formatted-value），null = 全部历史。 */
  startDate: null as string | null,
  endDate: null as string | null,
});

/** 逆序时即时提示；提交时 validateCreate 也会再拦一次（按钮 disabled 不阻止回显）。 */
const createDateError = computed(() =>
  validateDateRange(createForm.startDate, createForm.endDate),
);

function onStartDateChange(value: string | [string, string] | null) {
  createForm.startDate = Array.isArray(value) ? (value[0] ?? null) : value;
}

function onEndDateChange(value: string | [string, string] | null) {
  createForm.endDate = Array.isArray(value) ? (value[0] ?? null) : value;
}

/** R-22/R-24：策略下拉只列本人用户策略（默认副本就是普通策略），不再提供内置入口。 */
const strategyOptions = computed(() =>
  strategies.value.map((item) => ({
    label: item.source_template_key
      ? `${item.name || item.strategy_id}（默认）`
      : item.name || item.strategy_id,
    value: item.strategy_id,
  })),
);

const versionOptions = computed(() =>
  // B8：LEGACY 版本只读，不进入回测版本下拉。
  (strategyDetail.value?.versions ?? [])
    .filter((item) => item.runnable !== false)
    .map((item) => ({
      label: `v${item.version}${item.changelog ? ` · ${item.changelog}` : ""}`,
      value: item.version,
    })),
);

const selectedVersion = computed<StrategyVersion | null>(() => {
  const versions = (strategyDetail.value?.versions ?? []).filter(
    (item) => item.runnable !== false,
  );
  if (!versions.length) return null;
  return versions.find((item) => item.version === createForm.version) ?? versions[versions.length - 1];
});

/** 参数表单只按所选版本的 schema 渲染（不展示 JSON 文本域）。 */
const createFields = computed<ParamField[]>(() => {
  if (!createForm.strategyId) return [];
  return buildParamFields(selectedVersion.value?.params_schema ?? {});
});

const signalIntervalOptions = ["1m", "5m", "15m", "30m", "60m", "4h", "day"].map((value) => ({
  label: value,
  value,
}));

const executionIntervalOptions = [
  { label: "1m", value: "1m" },
  { label: "3m", value: "3m" },
  { label: "5m", value: "5m" },
];

const builtinIntervalOptions = [
  { label: "日线", value: "day" },
  { label: "15m", value: "15m" },
  { label: "1m", value: "1m" },
];

async function loadStrategies() {
  if (strategiesLoading.value) return;
  strategiesLoading.value = true;
  strategiesError.value = null;
  try {
    const list = (await strategiesApi.list()).strategies;
    const seq = ++_strategiesSeq;
    // 先展示列表，避免逐条详情（可能慢/挂起）阻塞回测弹窗。
    strategies.value = list;
    // B8：LEGACY 不可创建/重跑回测。列表 brief 目前不带 kind/runnable，
    // 后台逐条拉详情补全后过滤；详情失败时保留策略，避免误伤正常策略。
    void Promise.all(
      list.map(async (item) => {
        if (item.runnable !== undefined) return item.runnable;
        try {
          const detail = await strategiesApi.get(item.strategy_id);
          return detail.runnable !== false && detail.kind !== "LEGACY";
        } catch {
          return true;
        }
      }),
    ).then((runnable) => {
      if (seq !== _strategiesSeq) return;
      strategies.value = list.filter((_, index) => runnable[index]);
    });
  } catch (e) {
    strategiesError.value = errorText(e, "策略列表加载失败");
  } finally {
    strategiesLoading.value = false;
  }
}

async function loadInstruments() {
  if (instrumentsLoading.value) return;
  instrumentsLoading.value = true;
  instrumentsError.value = null;
  try {
    const resp = await marketApi.instruments();
    instruments.value = resp.instruments;
    liquidityMeta.value = resp.liquidity_meta ?? null;
    // 默认勾选散户组高 + 中（后端 default_symbols 权威）；旧响应回退高/中流动性。
    // 已有用户选择时不覆盖；stale 时后端给空集合 → 保持空并提示手动选择。
    if (createForm.symbolKeys.length === 0) {
      createForm.symbolKeys = treeKeysFromSymbols(
        defaultLiquiditySymbols(instruments.value, liquidityMeta.value),
      );
    }
  } catch (e) {
    instrumentsError.value = errorText(e, "品种列表加载失败，请重试");
  } finally {
    instrumentsLoading.value = false;
  }
}

async function openCreate() {
  // 打开弹窗时作废在途的策略详情请求（F-101）。
  _strategyDetailSeq += 1;
  createForm.strategyId = "";
  createForm.version = null;
  createForm.symbolKeys = [];
  createForm.signalIntervals = ["15m", "60m"];
  createForm.executionInterval = "1m";
  createForm.capital = "1000000";
  createForm.riskPct = "0.01";
  createForm.stopMultiplier = "2";
  createForm.paramValues = {};
  createForm.startDate = null;
  createForm.endDate = null;
  strategyDetail.value = null;
  createError.value = null;
  createOpen.value = true;
  if (strategies.value.length === 0 && !strategiesLoading.value) await loadStrategies();
  // R-22：默认选中本人默认副本；没有副本时退回第一条用户策略。
  // 不 await 详情：品种加载与弹窗交互不能被策略详情请求阻塞（F-101 同源）。
  const initialStrategy = defaultStrategyId(strategies.value);
  if (initialStrategy) void onStrategyChange(initialStrategy);
  if (instruments.value.length === 0 && !instrumentsLoading.value) {
    void loadInstruments();
  } else if (instruments.value.length > 0) {
    // 品种已缓存时不会再走 loadInstruments：这里补默认勾选，避免二次打开弹窗时默认丢失。
    createForm.symbolKeys = treeKeysFromSymbols(
      defaultLiquiditySymbols(instruments.value, liquidityMeta.value),
    );
  }
}

async function onStrategyChange(value: string | number | null) {
  const strategyId = value === null ? "" : String(value);
  // 每次切换都推进序号，旧策略详情响应不得覆盖新选择。
  const seq = ++_strategyDetailSeq;
  createForm.strategyId = strategyId;
  createForm.version = null;
  createForm.paramValues = {};
  strategyDetail.value = null;
  createError.value = null;
  if (!strategyId) return;
  try {
    const detail = await strategiesApi.get(strategyId);
    if (seq !== _strategyDetailSeq || createForm.strategyId !== strategyId) return;
    strategyDetail.value = detail;
    const latest = [...detail.versions].reverse().find((item) => item.runnable !== false);
    createForm.version = latest?.version ?? null;
  } catch (e) {
    if (seq !== _strategyDetailSeq || createForm.strategyId !== strategyId) return;
    createError.value = errorText(e, "策略详情加载失败");
  }
}

function onVersionChange(value: string | number | null) {
  createForm.version = typeof value === "number" ? value : null;
  createForm.paramValues = {};
}

function paramValue(field: ParamField): unknown {
  const raw = createForm.paramValues[field.key];
  return raw !== undefined ? raw : field.defaultValue;
}

function numberValue(field: ParamField): number | null {
  const raw = paramValue(field);
  if (raw === null || raw === undefined || raw === "") return null;
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : null;
}

function textValue(field: ParamField): string {
  const raw = paramValue(field);
  return raw === null || raw === undefined ? "" : String(raw);
}

function setParam(key: string, value: unknown) {
  createForm.paramValues = { ...createForm.paramValues, [key]: value };
}

/** schema enum → Naive UI Select 选项（lib 类型与组件联合类型不共享，显式收窄）。 */
function paramOptions(field: ParamField): SelectOption[] {
  return field.options as SelectOption[];
}

function validateCreate(): string | null {
  const symbolList = symbolsFromTreeKeys(createForm.symbolKeys);
  if (symbolList.length === 0) return "请至少选择一个品种";
  const capital = Number(createForm.capital);
  if (!Number.isFinite(capital) || capital <= 0) return "初始资金必须大于 0";
  const risk = Number(createForm.riskPct);
  if (!Number.isFinite(risk) || risk <= 0 || risk > 1) return "单笔风险比例需在 0~1 之间";
  const stop = Number(createForm.stopMultiplier);
  if (!Number.isFinite(stop) || stop <= 0) return "止损倍数必须大于 0";
  const dateError = validateDateRange(createForm.startDate, createForm.endDate);
  if (dateError) return dateError;
  if (!createForm.strategyId) return "请先在策略库创建策略，再提交回测";
  if (
    strategyDetail.value &&
    (strategyDetail.value.runnable === false || strategyDetail.value.kind === "LEGACY")
  ) {
    return "历史策略，需迁移后运行，不能创建回测";
  }
  if (createForm.version === null) return "请选择策略版本";
  if (createForm.signalIntervals.length === 0) return "用户策略回测必须选择至少一个信号周期";
  const params = buildParamValues(createFields.value, selectedVersion.value?.params, createForm.paramValues);
  const paramError = validateParamValues(createFields.value, params);
  if (paramError) return paramError;
  return null;
}

async function submitCreate() {
  if (creating.value) return;
  createError.value = null;
  const invalid = validateCreate();
  if (invalid) {
    createError.value = invalid;
    return;
  }
  creating.value = true;
  try {
    const params = buildParamValues(
      createFields.value,
      selectedVersion.value?.params,
      createForm.paramValues,
    );
    const payload: Record<string, unknown> = {
      symbols: symbolsFromTreeKeys(createForm.symbolKeys),
      initial_capital: createForm.capital,
      params,
      risk_per_trade_pct: createForm.riskPct,
      stop_multiplier: createForm.stopMultiplier,
      // R-11.3：始终显式发送；null 表示沿用全部历史（后端按可选日期解析）。
      start_date: createForm.startDate || null,
      end_date: createForm.endDate || null,
      // R-24：回测新建只使用用户策略（默认副本也是普通策略）。
      strategy_id: createForm.strategyId,
      strategy_version: createForm.version,
      signal_intervals: createForm.signalIntervals,
      execution_interval: createForm.executionInterval,
    };
    const result = await backtestApi.create(payload as never);
    createOpen.value = false;
    message.success("回测任务已提交");
    await refreshRuns();
    void router.push({ name: "backtest-detail", params: { runId: result.run_id } });
  } catch (e) {
    createError.value = errorText(e, "回测任务提交失败");
  } finally {
    creating.value = false;
  }
}

/* ---------------- 生命周期 ---------------- */

/** 路由参数是详情选择的唯一入口：push 后（或直接打开详情 URL）加载对应任务；
 *  切换任务先清空，旧标题/指标/曲线绝不冒充新任务（F-85）。 */
watch(
  () => props.runId,
  (runId) => {
    tradePage.value = 1;
    clearDetail();
    if (runId) void loadDetail();
  },
  { immediate: true },
);

onMounted(async () => {
  await Promise.all([refreshRuns(), isAdmin.value ? loadAdminUsers() : Promise.resolve()]);
  // 例行轮询静默（V14）：无 spinner/布局位移
  pollTimer = window.setInterval(async () => {
    await refreshRuns({ silent: true });
    const current = selectedRunId.value;
    if (!current) return;
    const item = runs.value.find((row) => row.run_id === current);
    if (!item) return;
    const previousStatus = run.value?.status;
    run.value = item;
    if (isRunning(item) && detailTab.value !== "chart") {
      try {
        const eq = await backtestApi.equity(current, 2000);
        if (selectedRunId.value === current) {
          equity.value = eq.points;
          await nextTick();
          drawEquity();
        }
      } catch {
        // 轮询权益失败不影响主流程
      }
    } else if (previousStatus && previousStatus !== item.status) {
      await loadDetail();
    }
  }, 2500);
  window.addEventListener("resize", resizeEquity);
});

onBeforeUnmount(() => {
  if (pollTimer !== null) window.clearInterval(pollTimer);
  cancelScan();
  window.removeEventListener("resize", resizeEquity);
  equityChart?.dispose();
  equityChart = null;
});
</script>

<template>
  <div class="backtest">
    <div class="page-head">
      <div class="head-left">
        <n-button
          v-if="detailMode"
          size="small"
          quaternary
          data-testid="backtest-back"
          @click="backToList"
        >
          ← 回测列表
        </n-button>
        <div>
          <div class="page-title">{{ detailMode ? "回测详情" : "回测" }}</div>
          <div class="page-sub">用户策略多周期回测 · 1m 执行 · L7/L8 换月</div>
        </div>
      </div>
      <n-space :size="8" :wrap="false">
        <n-button size="small" :disabled="compareIds.length < 2" @click="openCompare">对比{{ compareIds.length ? ` ${compareIds.length}` : "" }}</n-button>
        <n-button size="small" :loading="loading" data-testid="backtest-refresh" @click="manualRefresh">刷新</n-button>
        <n-button size="small" type="primary" data-testid="backtest-create" @click="openCreate">新建回测</n-button>
      </n-space>
    </div>

    <n-alert v-if="listError" type="error" closable class="page-alert" data-testid="backtest-list-error" @close="listError = null">
      <div class="alert-row">
        <span>{{ listError }}</span>
        <n-button size="tiny" tertiary data-testid="backtest-error-retry" @click="refreshRuns()">重试</n-button>
      </div>
    </n-alert>

    <div class="layout" :class="{ 'list-only': !detailMode }">
      <n-card class="list-card" title="任务">
        <template #header-extra>
          <n-space v-if="isAdmin" :size="6">
            <n-select
              :value="scope"
              :options="scopeOptions"
              size="tiny"
              style="width: 96px"
              data-testid="backtest-scope"
              @update:value="onScopeChange"
            />
            <n-select
              v-if="scope === 'owner'"
              :value="ownerId"
              :options="ownerOptions"
              size="tiny"
              style="width: 116px"
              placeholder="选择用户"
              data-testid="backtest-owner"
              @update:value="onOwnerChange"
            />
          </n-space>
        </template>
        <n-spin :show="loading">
          <div v-if="runs.length === 0 && !loading" class="empty-block">
            <n-empty description="还没有回测任务" />
          </div>
          <div
            v-for="item in runs"
            :key="item.run_id"
            class="run-item"
            :class="{ active: item.run_id === selectedRunId }"
            data-testid="backtest-run-row"
            @click="openRun(item.run_id)"
          >
            <div class="run-head">
              <span class="run-head-left">
                <n-checkbox
                  :checked="compareIds.includes(item.run_id)"
                  size="small"
                  @click.stop
                  @update:checked="(checked: boolean) => toggleCompare(item.run_id, checked)"
                />
                <span class="run-name">{{ strategyLabel(item) }}</span>
              </span>
              <n-tag size="small" :bordered="false" :type="statusType(item.status)">{{ backtestStatusLabel(item.status) }}</n-tag>
            </div>
            <div class="run-meta num">
              {{ (item.universe || []).join(", ") || "-" }} · {{ item.progress }}%
            </div>
            <div class="run-meta num" data-testid="backtest-run-range">
              区间 {{ formatRunRange(item.start_date, item.end_date) }}
            </div>
            <div class="run-foot">
              <span class="run-meta num run-id-line" :title="item.run_id">
                {{ fmtTime(item.created_at) }} · {{ item.run_id }}
              </span>
              <n-button
                v-if="item.status === 'PENDING' || item.status === 'RUNNING'"
                size="tiny"
                tertiary
                type="error"
                data-testid="backtest-run-cancel"
                @click.stop="askCancel(item)"
              >
                取消
              </n-button>
            </div>
          </div>
        </n-spin>
      </n-card>

      <n-card v-if="detailMode" class="detail-card" data-testid="backtest-detail-card">
        <div v-if="!run && !detailLoading && !detailError" class="empty-block"><n-empty description="任务不存在或无权访问" /></div>
        <n-spin v-else :show="detailLoading">
          <!-- 详情首包失败（run=null）也必须露出错误与重试，不能被空态吞掉 -->
          <n-alert v-if="detailError" type="error" :bordered="false" class="page-alert" data-testid="backtest-detail-error">
            <div class="alert-row">
              <span>{{ detailError }}</span>
              <n-button size="tiny" tertiary data-testid="backtest-detail-retry" @click="loadDetail">重试</n-button>
            </div>
          </n-alert>
          <template v-if="run">
          <div class="detail-head">
            <div class="detail-head-main">
              <div class="detail-title" :title="strategyLabel(run)">{{ strategyLabel(run) }}</div>
              <div class="strategy-meta num">
                <span class="meta-run" :title="run.run_id">{{ run.run_id }}</span>
                <span class="meta-dot">·</span>
                <span class="meta-universe" :title="(run.universe || []).join(', ')">
                  {{ (run.universe || []).join(", ") || "-" }}
                </span>
                <span class="meta-dot">·</span>
                <span>v{{ run.param_version }}</span>
                <span class="meta-dot">·</span>
                <span class="meta-time">{{ fmtTime(run.created_at) }}</span>
              </div>
            </div>
            <div class="detail-actions">
              <n-tag v-if="isRunning(run)" size="small" :bordered="false" type="warning">{{ run.progress }}%</n-tag>
              <n-button v-if="report" size="small" @click="exportReport">导出 JSON</n-button>
              <n-button v-if="allTrades.length" size="small" @click="exportTradesCsv">导出 CSV</n-button>
              <n-button v-if="isBuiltinRun && report && isAdmin" size="small" data-testid="backtest-scan" @click="openScan">参数扫描</n-button>
              <n-button v-if="isRunning(run)" size="small" type="error" data-testid="backtest-detail-cancel" @click="askCancel(run)">取消</n-button>
            </div>
          </div>

          <n-alert v-if="run.error" type="error" :bordered="false" class="page-alert">{{ errorText(run.error) }}</n-alert>
          <n-alert v-if="selectedMeta.rollUnverified > 0" type="warning" :bordered="false" class="page-alert">
            换月事件 {{ selectedMeta.rollVerified }} 个已验证，{{ selectedMeta.rollUnverified }} 个未验证；未验证事件可能影响换月附近盈亏。
          </n-alert>
          <n-alert v-if="selectedMeta.rollTqsdk > 0" type="info" :bordered="false" class="page-alert">
            本报告有 {{ selectedMeta.rollTqsdk }} 个换月边界价格来自 tqsdk 合约级报价，不是 TDX L7/L8 原始价。
          </n-alert>
          <n-alert v-if="selectedMeta.rollMappingExceptions > 0" type="warning" :bordered="false" class="page-alert">
            其中 {{ selectedMeta.rollMappingExceptions }} 个是显式接受的 vendor mapping 例外，换月日期/合约口径需留意。
          </n-alert>

          <!-- R-11.5（Q12=A）：一行主指标 + 次要信息 tooltip；原 6 指标卡保留。 -->
          <div class="summary-strip" data-testid="backtest-summary">
            <div class="summary-main">
              <span class="summary-item">
                <span class="summary-label">总收益</span>
                <span class="summary-value num" :class="metricClass(reportMetric('total_return_pct'))">{{ fmtNum(reportMetric('total_return_pct')) }}%</span>
              </span>
              <span class="summary-item">
                <span class="summary-label">最大回撤</span>
                <span class="summary-value num text-down">{{ fmtNum(reportMetric('max_drawdown_pct')) }}%</span>
              </span>
              <span class="summary-item">
                <span class="summary-label">夏普</span>
                <span class="summary-value num">{{ fmtNum(reportMetric('sharpe'), 3) }}</span>
              </span>
              <span class="summary-item">
                <span class="summary-label">胜率</span>
                <span class="summary-value num">{{ fmtNum(reportMetric('win_rate_pct')) }}%</span>
              </span>
              <span class="summary-item">
                <span class="summary-label">交易数</span>
                <span class="summary-value num">{{ fmtNum(reportMetric('trade_count'), 0) }}</span>
              </span>
            </div>
            <div class="summary-extra">
              <span class="summary-range num" data-testid="backtest-summary-range">
                区间 {{ formatRunRange(run.start_date, run.end_date) }}
              </span>
              <n-tooltip trigger="hover" placement="top">
                <template #trigger>
                  <span class="summary-secondary num" data-testid="backtest-summary-rolls">换月 {{ selectedMeta.rollCount }}</span>
                </template>
                <div class="summary-tooltip">
                  <div>已验证 {{ selectedMeta.rollVerified }} · 未验证 {{ selectedMeta.rollUnverified }}</div>
                  <div>tqsdk 边界价 {{ selectedMeta.rollTqsdk }} · mapping 例外 {{ selectedMeta.rollMappingExceptions }}</div>
                  <div>复权方式 {{ selectedMeta.rollAdjust }}</div>
                </div>
              </n-tooltip>
            </div>
          </div>

          <!-- W-RC-C15：成本折叠块；旧任务无 config.cost 时明确“旧成本口径/未记录”。 -->
          <n-collapse
            v-if="report"
            class="cost-collapse"
            :default-expanded-names="['cost']"
            data-testid="backtest-cost-block"
          >
            <n-collapse-item title="成本" name="cost">
              <div v-if="!costReport" class="cost-legacy cost-warn" data-testid="backtest-cost-legacy">
                旧成本口径（未记录），不可横向比较
              </div>
              <template v-else>
                <div class="cost-profiles" data-testid="backtest-cost-profiles">
                  <n-tooltip
                    v-for="profile in costReport.profile_versions"
                    :key="`${profile.symbol}-${profile.version}`"
                    trigger="hover"
                    placement="top"
                  >
                    <template #trigger>
                      <n-tag
                        size="small"
                        :bordered="false"
                        :type="costCalibrationTone(profile.source)"
                        data-testid="backtest-cost-profile"
                        :data-source="profile.source"
                      >
                        {{ profile.symbol }} v{{ profile.version }} · {{ costCalibrationText(profile.source) }}
                      </n-tag>
                    </template>
                    <div class="summary-tooltip">
                      <div>来源 {{ costSourceText(profile.source) }}</div>
                      <div>生效日 {{ profile.effective_from }}</div>
                    </div>
                  </n-tooltip>
                  <span v-if="costReport.profile_versions.length === 0" class="chart-note" data-testid="backtest-cost-profiles-empty">
                    版本未记录
                  </span>
                </div>

                <div class="cost-grid">
                  <div class="cost-item" data-testid="backtest-cost-commission">
                    <div class="cost-label">手续费合计</div>
                    <div class="cost-value num">{{ costMoneyText(costReport.commission_total) }}</div>
                  </div>
                  <div class="cost-item" data-testid="backtest-cost-slippage">
                    <div class="cost-label">滑点</div>
                    <div class="cost-value num">{{ slippageSummary(costReport) }}</div>
                  </div>
                  <div class="cost-item" data-testid="backtest-cost-roll">
                    <div class="cost-label">换月成本</div>
                    <div class="cost-value num">{{ costMoneyText(costReport.roll_cost) }}</div>
                  </div>
                  <div class="cost-item" data-testid="backtest-cost-margin-peak">
                    <div class="cost-label">保证金峰值</div>
                    <div class="cost-value num">{{ costMoneyText(costReport.margin_peak) }}</div>
                  </div>
                  <div class="cost-item" data-testid="backtest-cost-margin-util">
                    <div class="cost-label">峰值占比</div>
                    <div class="cost-value num">{{ costPct(costReport.margin_peak_utilization_pct) }}</div>
                  </div>
                  <div class="cost-item" data-testid="backtest-cost-margin-rejects">
                    <div class="cost-label">保证金不足拒绝</div>
                    <div class="cost-value num">{{ costValue(costReport.margin_insufficient_rejects, 0) }}</div>
                  </div>
                </div>

                <div class="cost-note" data-testid="backtest-cost-note">
                  手续费 = 交易所标准（{{ commissionModeLabel(costReport.commission_mode) }}）+ 每手加收
                  {{ brokerPerLotText(costReport.broker_per_lot_fee) }}。
                </div>
                <div
                  class="cost-note"
                  :class="costReport.comparable ? 'text-flat' : 'cost-warn'"
                  data-testid="backtest-cost-calibration"
                >
                  {{ costReport.comparable
                    ? "费率来源为券商结算单（已校准），成本口径可用于实盘对照。"
                    : "基准未校准：默认费率为交易所标准 + 券商加收估算，成本只用于相对比较，不代表实盘逐笔一致。" }}
                </div>
              </template>
            </n-collapse-item>
          </n-collapse>

          <div class="metrics">
            <div class="metric"><div class="metric-label">总收益</div><div class="metric-value num" :class="metricClass(reportMetric('total_return_pct'))">{{ fmtNum(reportMetric('total_return_pct')) }}%</div></div>
            <div class="metric"><div class="metric-label">最大回撤</div><div class="metric-value num text-down">{{ fmtNum(reportMetric('max_drawdown_pct')) }}%</div></div>
            <div class="metric"><div class="metric-label">夏普</div><div class="metric-value num">{{ fmtNum(reportMetric('sharpe'), 3) }}</div></div>
            <div class="metric"><div class="metric-label">胜率</div><div class="metric-value num">{{ fmtNum(reportMetric('win_rate_pct')) }}%</div></div>
            <div class="metric"><div class="metric-label">交易</div><div class="metric-value num">{{ fmtNum(reportMetric('trade_count'), 0) }}</div></div>
            <div class="metric"><div class="metric-label">换月</div><div class="metric-value num">{{ selectedMeta.rollCount }}</div></div>
          </div>

          <div class="chart-block">
            <div class="chart-head">
              <span class="section-label">权益曲线</span>
              <span class="chart-note">执行周期 {{ selectedMeta.executionInterval }} · 信号周期 {{ selectedMeta.signalIntervals.join(" / ") || "-" }} · 换月 {{ selectedMeta.rollAdjust }}</span>
            </div>
            <div v-if="equity.length" ref="equityDom" class="equity-dom" />
            <n-empty v-else description="暂无权益数据（任务完成后显示）" class="chart-empty" />
          </div>

          <n-tabs :value="detailTab" type="line" class="detail-tabs" @update:value="onTabChange">
            <n-tab-pane name="trades" tab="交易明细">
              <div class="trades-head">
                <span class="chart-note">点击成交行可在 K 线中定位该笔买卖点；手续费带 ▾ 可展开逐笔构成，无 ▾ 为旧任务/无逐笔明细</span>
                <span class="chart-note num" data-testid="backtest-trades-total">共 {{ tradeTotal }} 笔</span>
              </div>
              <n-alert v-if="tradesError" type="error" :bordered="false" class="page-alert">
                <div class="alert-row">
                  <span>{{ tradesError }}</span>
                  <n-button size="tiny" tertiary @click="loadTradePage(tradePage)">重试</n-button>
                </div>
              </n-alert>
              <div v-if="tradeItems.length" class="trade-table">
                <div class="trade-row trade-head-row">
                  <span>时间</span><span>品种/合约</span><span>方向</span><span>开平</span><span>手数</span><span>价格</span><span>手续费</span><span>滑点</span><span>盈亏</span>
                </div>
                <template v-for="(trade, index) in tradeItems" :key="tradeRowKey(trade, index)">
                  <div
                    class="trade-row trade-row-clickable"
                    data-testid="backtest-trade-row"
                    role="button"
                    tabindex="0"
                    :title="`查看 ${trade.symbol} ${fmtTime(trade.ts)} 的 K 线买卖点`"
                    @click="openTradeOnChart(trade)"
                    @keydown.enter="openTradeOnChart(trade)"
                    @keydown.space.prevent="openTradeOnChart(trade)"
                  >
                    <span class="num">{{ fmtTime(trade.ts) }}</span>
                    <span class="num">{{ trade.symbol }} / {{ trade.contract }}</span>
                    <span>{{ sideLabel(trade.direction) }}</span>
                    <span>{{ offsetLabel(trade.offset) }}</span>
                    <span class="num">{{ fmtNum(trade.quantity, 0) }}</span>
                    <span class="num">{{ fmtNum(trade.price, 2) }}</span>
                    <span class="num fee-cell" data-testid="backtest-trade-fee">
                      <span
                        v-if="trade.fee_detail"
                        class="fee-toggle"
                        role="button"
                        tabindex="0"
                        :aria-expanded="Boolean(expandedFeeRows[tradeRowKey(trade, index)])"
                        data-testid="backtest-trade-fee-toggle"
                        :title="expandedFeeRows[tradeRowKey(trade, index)] ? '收起手续费构成' : '展开手续费构成'"
                        @click.stop="toggleFeeDetail(tradeRowKey(trade, index))"
                        @keydown.enter.stop="toggleFeeDetail(tradeRowKey(trade, index))"
                        @keydown.space.prevent.stop="toggleFeeDetail(tradeRowKey(trade, index))"
                      >
                        {{ fmtNum(trade.commission) }} <i class="fee-caret">{{ expandedFeeRows[tradeRowKey(trade, index)] ? "▴" : "▾" }}</i>
                      </span>
                      <template v-else>
                        {{ fmtNum(trade.commission) }}
                        <span
                          class="fee-missing"
                          title="无逐笔明细（旧任务），手续费不可展开"
                          data-testid="backtest-trade-fee-missing"
                        >无明细</span>
                      </template>
                    </span>
                    <span class="num" data-testid="backtest-trade-slippage">{{ costValue(trade.slippage_cost) }}</span>
                    <span class="num" :class="metricClass(trade.pnl)">{{ fmtNum(trade.pnl) }}</span>
                  </div>
                  <div
                    v-if="trade.fee_detail && expandedFeeRows[tradeRowKey(trade, index)]"
                    class="fee-detail"
                    data-testid="backtest-trade-fee-detail"
                  >
                    <span v-for="row in feeDetailRows(trade) ?? []" :key="row.label" class="fee-detail-item">
                      <span class="fee-detail-label">{{ row.label }}</span>
                      <span class="num">{{ row.value }}</span>
                    </span>
                  </div>
                </template>
              </div>
              <n-spin v-else :show="tradesLoading">
                <n-empty description="暂无成交记录" class="chart-empty" />
              </n-spin>
              <div class="trade-pager">
                <n-pagination
                  v-model:page="tradePage"
                  v-model:page-size="tradePageSize"
                  size="small"
                  :item-count="tradeTotal"
                  :page-sizes="[100, 200, 500]"
                  show-size-picker
                  @update:page="loadTradePage"
                  @update:page-size="onTradePageSize"
                />
              </div>
            </n-tab-pane>

            <n-tab-pane name="timeline" tab="状态时间线">
              <backtest-timeline
                :run-id="run.run_id"
                :report="report"
                :symbols="symbols"
                @locate="locateTimelineEvent"
              />
            </n-tab-pane>

            <n-tab-pane name="chart" tab="K 线买卖点">
              <div class="chart-head">
                <span class="chart-note">
                  买卖点按当前周期定位；买红、卖绿、平仓灰（平多/平空区分），文字白色
                </span>
                <n-space>
                  <n-select
                    v-model:value="chartSymbol"
                    :options="chartSymbolOptions"
                    size="tiny"
                    style="width: 100px"
                    @update:value="onChartSymbolChange"
                  />
                  <n-select v-model:value="chartInterval" :options="chartIntervalOptions" size="tiny" style="width: 82px" @update:value="onChartIntervalChange" />
                </n-space>
              </div>
              <n-alert v-if="chartError" type="error" :bordered="false" class="page-alert">{{ chartError }}</n-alert>
              <n-alert
                v-if="tradeRangeNotice"
                type="info"
                :bordered="false"
                class="page-alert"
                data-testid="backtest-trade-range-note"
              >
                {{ tradeRangeNotice }}
              </n-alert>
              <div class="marker-legend">
                <span class="legend-item"><i class="legend-dot legend-buy" />买（开多）</span>
                <span class="legend-item"><i class="legend-dot legend-sell" />卖（开空）</span>
                <span class="legend-item"><i class="legend-dot legend-flat" />平多 / 平空</span>
                <span class="legend-item"><i class="legend-dot legend-roll" />换月</span>
                <span class="chart-note">默认不叠加均线（可手动开启）</span>
              </div>
              <n-spin :show="chartLoading">
                <div class="backtest-chart">
                  <KLineChart
                    v-if="bars.length"
                    :bars="bars"
                    :symbol="activeChartSymbol"
                    :interval="chartInterval"
                    :markers="markers"
                    :focus-ts="focusTs"
                    :initial-overlay="[]"
                  />
                  <n-empty v-else description="当前周期暂无 K 线数据" class="chart-empty" />
                </div>
              </n-spin>
            </n-tab-pane>
          </n-tabs>

          <n-collapse v-if="rollEvents.length" class="roll-collapse">
            <n-collapse-item :title="`换月事件（${rollEvents.length}）`" name="rolls">
              <div class="roll-table">
                <div class="roll-row roll-head-row">
                  <span>时间</span><span>品种</span><span>旧合约 → 新合约</span><span>旧价</span><span>新价</span><span>来源</span><span>成本</span>
                </div>
                <div v-for="(event, index) in rollEvents" :key="`${event.symbol}-${event.ts}-${index}`" class="roll-row">
                  <span class="num">{{ fmtTime(event.ts) }}</span>
                  <span class="num">{{ event.symbol }}</span>
                  <span class="num">{{ event.old_contract }} → {{ event.new_contract }}</span>
                  <span class="num">{{ fmtNum(event.old_price, 2) }}</span>
                  <span class="num">{{ fmtNum(event.new_price, 2) }}</span>
                  <n-tag size="tiny" :bordered="false" :type="rollSourceType(event)">{{ rollSourceLabel(event) }}</n-tag>
                  <span class="num" data-testid="backtest-roll-cost">{{ rollCostCell(event.cost) }}</span>
                </div>
              </div>
            </n-collapse-item>
          </n-collapse>
          </template>
          <!-- 首包请求进行中：保持占位，不闪“选择左侧任务”空态 -->
          <div v-else-if="!detailError" class="detail-loading-placeholder" />
        </n-spin>
      </n-card>
    </div>

    <n-modal
      v-model:show="createOpen"
      preset="card"
      title="新建回测"
      style="width: 620px; max-width: 94vw"
      :content-style="{ maxHeight: 'calc(100vh - 220px)', overflowY: 'auto' }"
      data-testid="backtest-create-modal"
      :mask-closable="!creating"
      :close-on-esc="!creating"
      :closable="!creating"
    >
      <n-alert v-if="createError" type="error" :bordered="false" class="page-alert" data-testid="backtest-create-error">
        {{ createError }}
      </n-alert>
      <n-form label-placement="top" size="small" class="create-form">
        <n-form-item label="策略" required>
          <n-select
            :value="createForm.strategyId || null"
            :options="strategyOptions"
            :loading="strategiesLoading"
            placeholder="选择用户策略（默认策略在策略库中可编辑）"
            data-testid="backtest-strategy-select"
            @update:value="onStrategyChange"
          />
        </n-form-item>
        <n-alert v-if="strategiesError" type="warning" :bordered="false" class="page-alert">{{ strategiesError }}</n-alert>
        <n-alert
          v-else-if="!strategiesLoading && strategies.length === 0"
          type="warning"
          :bordered="false"
          class="page-alert"
          data-testid="backtest-no-strategy"
        >
          还没有可用的用户策略，请先到「策略库」新建策略（新用户的默认策略会出现在列表中）。
        </n-alert>

        <n-form-item label="策略版本" required>
          <n-select
            :value="createForm.version"
            :options="versionOptions"
            placeholder="选择版本"
            data-testid="backtest-version-select"
            @update:value="onVersionChange"
          />
        </n-form-item>

        <n-form-item label="品种" required>
          <div class="field-block">
            <n-tree-select
              v-model:value="createForm.symbolKeys"
              :options="instrumentTree"
              :render-label="renderInstrumentLabel"
              multiple
              checkable
              check-strategy="child"
              default-expand-all
              filterable
              :loading="instrumentsLoading"
              placeholder="按交易所门槛 / 散户可做分组选择品种"
              data-testid="backtest-instrument-select"
              style="width: 100%"
            />
            <div v-if="instrumentsError" class="field-error">
              {{ instrumentsError }}
              <n-button size="tiny" tertiary @click="loadInstruments">重试</n-button>
            </div>
            <n-alert
              v-if="liquidityNotice"
              type="warning"
              :bordered="false"
              closable
              class="liquidity-notice"
              data-testid="backtest-liquidity-notice"
            >
              {{ liquidityNotice }}
            </n-alert>
            <div v-if="!instrumentsError" class="field-hint">
              散户组高/中评级默认勾选；50 万/10 万门槛组不参与默认排名。分组标题可全选，全部品种均可手动勾选。
            </div>
          </div>
        </n-form-item>

        <n-form-item label="信号周期" required>
          <n-select v-model:value="createForm.signalIntervals" multiple :options="signalIntervalOptions" placeholder="至少选择一个信号周期" />
        </n-form-item>
        <n-form-item label="执行周期">
          <n-select v-model:value="createForm.executionInterval" :options="executionIntervalOptions" />
        </n-form-item>

        <n-form-item label="回测区间（可选）">
          <div class="field-block">
            <div class="date-range">
              <n-date-picker
                :formatted-value="createForm.startDate"
                type="date"
                value-format="yyyy-MM-dd"
                placeholder="开始日期"
                clearable
                style="width: 100%"
                data-testid="backtest-start-date"
                @update:formatted-value="onStartDateChange"
              />
              <span class="date-sep">至</span>
              <n-date-picker
                :formatted-value="createForm.endDate"
                type="date"
                value-format="yyyy-MM-dd"
                placeholder="结束日期"
                clearable
                style="width: 100%"
                data-testid="backtest-end-date"
                @update:formatted-value="onEndDateChange"
              />
            </div>
            <div v-if="createDateError" class="field-error" data-testid="backtest-date-error">{{ createDateError }}</div>
            <div v-else class="field-hint">不填则回测全部历史；按自然日含起止，格式 YYYY-MM-DD。</div>
          </div>
        </n-form-item>

        <n-form-item label="初始资金" required>
          <n-input v-model:value="createForm.capital" placeholder="1000000" />
        </n-form-item>
        <n-form-item label="单笔风险比例" required>
          <div class="field-block">
            <n-input v-model:value="createForm.riskPct" placeholder="0.01" data-testid="backtest-risk-pct" />
            <div class="field-hint">每笔交易允许亏损的账户权益占比，取值 0~1（如 0.01 = 1%）。</div>
          </div>
        </n-form-item>
        <n-form-item label="止损倍数" required>
          <div class="field-block">
            <n-input v-model:value="createForm.stopMultiplier" placeholder="2" data-testid="backtest-stop-multiplier" />
            <div class="field-hint">止损距离 = ATR × 倍数，倍数越大止损越宽松。</div>
          </div>
        </n-form-item>

        <div class="section-label param-title">策略参数（按版本 schema）</div>
        <div v-if="createFields.length" class="param-form" data-testid="backtest-param-form">
          <n-form-item v-for="field in createFields" :key="field.key" :label="field.label">
            <div class="field-block">
              <n-select
                v-if="field.type === 'enum'"
                :value="paramValue(field) as string | number | null"
                :options="paramOptions(field)"
                @update:value="(value: string | number | null) => setParam(field.key, value)"
              />
              <n-switch
                v-else-if="field.type === 'bool'"
                :value="Boolean(paramValue(field))"
                @update:value="(value: boolean) => setParam(field.key, value)"
              />
              <n-input-number
                v-else-if="field.type === 'int' || field.type === 'float'"
                :value="numberValue(field)"
                :min="field.min ?? undefined"
                :max="field.max ?? undefined"
                :step="field.step ?? undefined"
                :precision="field.type === 'int' ? 0 : undefined"
                style="width: 100%"
                @update:value="(value: number | null) => setParam(field.key, value)"
              />
              <n-input
                v-else
                :value="textValue(field)"
                @update:value="(value: string) => setParam(field.key, value)"
              />
              <div v-if="field.description" class="field-hint">{{ field.description }}</div>
            </div>
          </n-form-item>
        </div>
        <div v-else class="param-empty">该版本未声明参数 schema，将使用版本默认参数。</div>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" :disabled="creating" @click="createOpen = false">取消</n-button>
          <n-button
            size="small"
            type="primary"
            :loading="creating"
            :disabled="!createForm.strategyId || strategiesLoading"
            data-testid="backtest-create-submit"
            @click="submitCreate"
          >
            提交回测
          </n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal
      v-model:show="cancelOpen"
      preset="card"
      title="取消回测任务"
      style="width: 480px; max-width: 94vw"
      data-testid="backtest-cancel-modal"
      :mask-closable="!cancelling"
      :close-on-esc="!cancelling"
      :closable="!cancelling"
    >
      <div class="confirm-body">
        <p>确定取消回测任务 <span class="num">{{ cancelTarget?.run_id }}</span>？</p>
        <p class="muted">{{ cancelTarget ? strategyLabel(cancelTarget) : "" }} · {{ (cancelTarget?.universe || []).join(", ") }}</p>
        <p class="muted">取消提交后任务会在检查点停止，已完成部分不会回滚。</p>
      </div>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" :disabled="cancelling" @click="closeCancel">保留任务</n-button>
          <n-button size="small" type="error" :loading="cancelling" data-testid="backtest-cancel-confirm" @click="confirmCancel">确认取消</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="compareOpen" preset="card" title="回测对比" style="width: var(--modal-w-lg); max-width: var(--modal-viewport-cap)">
      <n-spin :show="compareLoading">
        <n-alert v-if="compareError" type="warning" :bordered="false" class="page-alert">{{ compareError }}</n-alert>
        <div v-if="compareReports.length < 2" class="empty-block"><n-empty description="至少选择 2 个已完成任务" /></div>
        <div v-else class="compare-table">
          <div
            class="compare-row compare-head"
            :style="{ gridTemplateColumns: `150px repeat(${compareReports.length}, minmax(140px, 1fr))` }"
          >
            <span>指标</span>
            <span v-for="row in compareReports" :key="row.run.run_id" class="num">{{ row.run.run_id }}</span>
          </div>
          <div
            v-for="row in compareRows"
            :key="row.label"
            class="compare-row"
            :style="{ gridTemplateColumns: `150px repeat(${compareReports.length}, minmax(140px, 1fr))` }"
          >
            <span>{{ row.label }}</span>
            <span v-for="(value, index) in row.values" :key="`${row.label}-${index}`" class="num">{{ value }}</span>
          </div>
          <div
            class="compare-row"
            :style="{ gridTemplateColumns: `150px repeat(${compareReports.length}, minmax(140px, 1fr))` }"
          >
            <span>策略 / 版本</span>
            <span v-for="row in compareReports" :key="`meta-${row.run.run_id}`" class="num">
              {{ strategyLabel(row.run) }} / v{{ row.run.param_version }}
            </span>
          </div>
        </div>
      </n-spin>
    </n-modal>

    <n-modal v-model:show="scanOpen" preset="card" title="参数扫描（内置策略）" style="width: 620px; max-width: 94vw" class="modal-card" data-testid="backtest-scan-modal" @update:show="onScanShow">
      <n-alert v-if="scanError" type="error" :bordered="false" class="page-alert" data-testid="backtest-scan-error">{{ scanError }}</n-alert>
      <n-form label-placement="top" size="small">
        <n-form-item label="品种" required>
          <div class="field-block">
            <n-tree-select
              v-model:value="scanForm.symbolKeys"
              :options="instrumentTree"
              :render-label="renderInstrumentLabel"
              multiple
              checkable
              check-strategy="child"
              default-expand-all
              filterable
              :loading="instrumentsLoading"
              placeholder="按交易所门槛 / 散户可做分组选择品种"
              data-testid="backtest-scan-instruments"
              style="width: 100%"
            />
            <div class="scan-symbol-actions">
              <n-space :size="6">
                <n-button size="tiny" data-testid="backtest-scan-symbols-all" @click="selectAllScanSymbols">全选</n-button>
                <n-button size="tiny" data-testid="backtest-scan-symbols-clear" @click="clearScanSymbols">清空</n-button>
              </n-space>
              <span class="field-hint">已选 {{ scanForm.symbolKeys.length }} 个；至少选择 1 个</span>
            </div>
            <div v-if="instrumentsError" class="field-error">
              {{ instrumentsError }}
              <n-button size="tiny" tertiary @click="loadInstruments">重试</n-button>
            </div>
            <n-alert
              v-if="liquidityNotice"
              type="warning"
              :bordered="false"
              closable
              class="liquidity-notice"
              data-testid="backtest-scan-liquidity-notice"
            >
              {{ liquidityNotice }}
            </n-alert>
          </div>
        </n-form-item>
        <n-form-item label="信号周期" required>
          <div class="field-block">
            <n-select
              v-model:value="scanForm.signalInterval"
              :options="builtinIntervalOptions"
              data-testid="backtest-scan-signal-interval"
            />
            <div class="field-hint">本轮只支持单个信号周期；多周期扫描留待 B8。</div>
          </div>
        </n-form-item>
        <n-form-item label="回测区间（可选）">
          <div class="field-block">
            <div class="date-range">
              <n-date-picker
                :formatted-value="scanForm.startDate"
                type="date"
                value-format="yyyy-MM-dd"
                placeholder="开始日期"
                clearable
                style="width: 100%"
                data-testid="backtest-scan-start-date"
                @update:formatted-value="onScanStartDateChange"
              />
              <span class="date-sep">至</span>
              <n-date-picker
                :formatted-value="scanForm.endDate"
                type="date"
                value-format="yyyy-MM-dd"
                placeholder="结束日期"
                clearable
                style="width: 100%"
                data-testid="backtest-scan-end-date"
                @update:formatted-value="onScanEndDateChange"
              />
            </div>
            <div v-if="scanDateError" class="field-error" data-testid="backtest-scan-date-error">{{ scanDateError }}</div>
            <div v-else class="field-hint">不填则扫描全部历史；按自然日含起止，格式 YYYY-MM-DD。</div>
          </div>
        </n-form-item>
        <n-form-item label="基础参数（内置 TREND_ATR）">
          <div class="field-block">
            <div class="scan-param-grid">
              <div v-for="field in BUILTIN_SCAN_PARAM_FIELDS" :key="field.key" class="scan-param-item">
                <span class="scan-param-label">{{ field.label }}</span>
                <n-input-number
                  :value="scanParamValue(field.key)"
                  :min="field.min"
                  :step="1"
                  :precision="0"
                  style="width: 100%"
                  :data-testid="`backtest-scan-param-${field.key}`"
                  @update:value="(value: number | null) => setScanParam(field.key, value)"
                />
              </div>
            </div>
            <div class="field-hint">初值取自当前任务 config.params，缺失时用内置策略默认值。</div>
          </div>
        </n-form-item>
        <n-form-item label="扫描网格（最多 2 个参数）">
          <div class="field-block">
            <div
              v-for="(row, index) in scanForm.gridRows"
              :key="index"
              class="scan-grid-row"
              data-testid="backtest-scan-grid-row"
            >
              <n-select
                :value="row.key"
                :options="scanGridKeyOptions(index)"
                placeholder="参数名"
                :data-testid="`backtest-scan-grid-key-${index}`"
                @update:value="(value: string | number | null) => setScanGridKey(index, value)"
              />
              <n-input
                :value="row.values"
                placeholder="值列表，如 5, 10, 20"
                :data-testid="`backtest-scan-grid-values-${index}`"
                @update:value="(value: string) => setScanGridValues(index, value)"
              />
              <n-button
                size="tiny"
                quaternary
                :disabled="scanForm.gridRows.length <= 1"
                :data-testid="`backtest-scan-grid-remove-${index}`"
                @click="removeScanGridRow(index)"
              >
                删除
              </n-button>
            </div>
            <div class="scan-grid-actions">
              <n-button
                size="tiny"
                :disabled="scanForm.gridRows.length >= 2"
                data-testid="backtest-scan-grid-add"
                @click="addScanGridRow"
              >
                + 添加参数
              </n-button>
              <span class="field-hint">值用逗号/空格分隔正整数；不接受 JSON 文本。</span>
            </div>
          </div>
        </n-form-item>
        <n-form-item label="初始资金 / 风险 / 止损">
          <n-space>
            <n-input v-model:value="scanForm.capital" style="width: 130px" data-testid="backtest-scan-capital" />
            <n-input v-model:value="scanForm.riskPct" style="width: 100px" data-testid="backtest-scan-risk" />
            <n-input v-model:value="scanForm.stopMultiplier" style="width: 100px" data-testid="backtest-scan-stop" />
          </n-space>
        </n-form-item>
      </n-form>
      <n-spin :show="scanLoading">
        <div v-if="scanResults.length" class="scan-table">
          <div class="scan-row scan-head">
            <span>参数</span><span>总收益 %</span><span>最大回撤 %</span><span>夏普</span><span>交易</span>
          </div>
          <div v-for="(row, index) in scanResults" :key="index" class="scan-row num">
            <span>{{ Object.entries(row.params).map(([k, v]) => `${k}=${v}`).join(" · ") }}</span>
            <span :class="metricClass(row.total_return_pct)">{{ fmtNum(row.total_return_pct) }}</span>
            <span class="text-down">{{ fmtNum(row.max_drawdown_pct) }}</span>
            <span>{{ fmtNum(row.sharpe, 3) }}</span>
            <span>{{ row.round_trips }}</span>
          </div>
        </div>
        <div v-else-if="!scanLoading" class="scan-hint">填写网格后点击“开始扫描”；参数组合较多时会同步计算，请等待返回。</div>
      </n-spin>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" data-testid="backtest-scan-close" @click="closeScan">关闭</n-button>
          <n-button
            v-if="scanLoading"
            size="small"
            type="error"
            data-testid="backtest-scan-cancel"
            @click="cancelScan"
          >
            取消扫描
          </n-button>
          <n-button
            size="small"
            type="primary"
            :loading="scanLoading"
            data-testid="backtest-scan-submit"
            @click="submitScan"
          >
            开始扫描
          </n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.backtest { padding: 4px 0 24px; }
.page-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.head-left { display: flex; align-items: center; gap: 8px; min-width: 0; }
.page-title { font-size: var(--page-title-size); font-weight: 600; }
.page-sub { margin-top: 4px; font-size: 12px; color: var(--text-tertiary); }
.page-alert { margin-bottom: 10px; }
.alert-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.layout { display: grid; grid-template-columns: var(--col-rail) minmax(0, 1fr); gap: var(--page-gap); }
.layout.list-only { grid-template-columns: minmax(0, 1fr); }
.list-card, .detail-card { min-height: 560px; }
.run-item { padding: 9px 10px; border-radius: 8px; cursor: pointer; border: 1px solid transparent; margin-bottom: 4px; }
.run-item:hover { background: var(--bg-hover); }
.run-item.active { background: var(--accent-soft); border-color: var(--accent); }
.run-head { display: flex; justify-content: space-between; gap: 8px; align-items: center; }
.run-head-left { display: flex; align-items: center; gap: 6px; min-width: 0; }
.run-name { font-size: 12px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.run-meta { margin-top: 3px; font-size: 11px; color: var(--text-tertiary); }
.run-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.run-id-line { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.trades-head { display: flex; justify-content: space-between; gap: 8px; padding: 4px 0 6px; }
.detail-head { display: flex; align-items: center; flex-wrap: nowrap; justify-content: space-between; gap: 12px; margin-bottom: 8px; }
.detail-head-main { flex: 1 1 auto; min-width: 0; }
.detail-title { font-size: 16px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.strategy-meta { display: flex; align-items: center; min-width: 0; margin-top: 4px; font-size: 12px; color: var(--text-tertiary); white-space: nowrap; }
.meta-run { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.meta-universe { flex: 0 4 auto; min-width: 0; max-width: 280px; overflow: hidden; text-overflow: ellipsis; }
.meta-time { flex: 0 0 auto; }
.meta-dot { flex: 0 0 auto; }
.detail-actions { display: flex; align-items: center; flex: 0 0 auto; gap: 8px; }
.metrics { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; margin: 12px 0; }
.summary-strip { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; margin-top: 12px; padding: 8px 12px; border: 1px solid var(--border); border-radius: 8px; }
.summary-main { display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px 16px; min-width: 0; }
.summary-item { display: inline-flex; align-items: baseline; gap: 6px; min-width: 0; white-space: nowrap; }
.summary-label { font-size: 11px; color: var(--text-tertiary); }
.summary-value { font-size: 14px; font-weight: 600; }
.summary-extra { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; margin-left: auto; min-width: 0; }
.summary-range { font-size: 11px; color: var(--text-tertiary); white-space: nowrap; }
.summary-secondary { font-size: 11px; color: var(--text-secondary); white-space: nowrap; cursor: default; }
.summary-tooltip { font-size: 12px; line-height: 1.6; }
.metric { padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; min-width: 0; }
.metric-label { font-size: 11px; color: var(--text-tertiary); }
.metric-value { margin-top: 4px; font-size: 24px; font-weight: 600; white-space: nowrap; }
.chart-block { margin-top: 14px; }
.chart-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.section-label { font-size: 12px; color: var(--text-secondary); }
.chart-note { font-size: 11px; color: var(--text-tertiary); }
/* KLineChart 的绘图区高度取自父级确定高度（详情页由 flex 链分配）；
   回测页没有高度链，沿用旧的固定 460px（klinecharts 内部 height:100% 需要它）。
   flex:none 覆盖组件的 flex:1（flex-basis:0 会让 height 失效）。 */
.backtest-chart :deep(.kline-chart-stage) { height: 460px; flex: none; }
.equity-dom { width: 100%; height: 220px; }
.chart-empty { padding: 28px 0; }
.detail-tabs { margin-top: 16px; }
.trade-table { border-top: 1px solid var(--border); overflow-x: auto; }
.roll-table { border-top: 1px solid var(--border); overflow-x: auto; }
.roll-row { display: grid; grid-template-columns: 1.1fr .6fr 1.6fr .8fr .8fr 1.1fr .9fr; gap: 8px; padding: 7px 4px; border-bottom: 1px solid var(--border); font-size: 12px; align-items: center; min-width: 780px; }
.roll-head-row { color: var(--text-tertiary); font-size: 11px; }
.trade-row { display: grid; grid-template-columns: 1.2fr 1.3fr .6fr .8fr .6fr .9fr .9fr .9fr .9fr; gap: 8px; padding: 8px 4px; border-bottom: 1px solid var(--border); font-size: 12px; min-width: 920px; }
.trade-head-row { color: var(--text-tertiary); font-size: 11px; }
.trade-row-clickable { cursor: pointer; border-radius: 4px; }
.trade-row-clickable:hover,
.trade-row-clickable:focus-visible { background: var(--bg-hover); outline: none; }
.fee-cell { white-space: nowrap; }
.fee-toggle { display: inline-flex; align-items: center; gap: 4px; cursor: pointer; color: var(--accent); border-radius: 3px; }
.fee-toggle:hover,
.fee-toggle:focus-visible { background: var(--bg-hover); outline: none; }
.fee-caret { font-style: normal; font-size: 10px; color: var(--text-tertiary); }
.fee-missing { margin-left: 4px; font-size: 10px; color: var(--text-tertiary); cursor: help; }
.fee-detail {
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px 18px;
  padding: 7px 12px; margin: -1px 0 6px; border-bottom: 1px solid var(--border);
  background: var(--bg-hover); border-radius: 0 0 6px 6px;
  font-size: 11px; color: var(--text-secondary); min-width: 920px;
}
.fee-detail-item { display: inline-flex; align-items: baseline; gap: 5px; white-space: nowrap; }
.fee-detail-label { color: var(--text-tertiary); }
.trade-pager { display: flex; justify-content: flex-end; margin-top: 10px; }
.roll-collapse { margin-top: 14px; }
.cost-collapse { margin-top: 10px; }
.cost-profiles { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 10px; }
.cost-legacy { padding: 10px 12px; font-size: 12px; color: var(--text-tertiary); border: 1px dashed var(--border); border-radius: 8px; }
.cost-grid { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; }
.cost-item { padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; min-width: 0; }
.cost-label { font-size: 11px; color: var(--text-tertiary); white-space: nowrap; }
.cost-value { margin-top: 3px; font-size: 14px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.cost-note { margin-top: 8px; font-size: 11px; color: var(--text-tertiary); line-height: 1.6; }
.cost-warn { color: var(--warn); }
@media (max-width: 1100px) { .cost-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
.list-card .empty-block,
.detail-card .empty-block {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 320px;
  padding: 24px 0;
}
.detail-loading-placeholder { min-height: 200px; }
.num { font-variant-numeric: tabular-nums; }
.marker-legend { display: flex; align-items: center; flex-wrap: wrap; gap: 14px; margin: 4px 0 8px; font-size: 11px; color: var(--text-secondary); }
.legend-item { display: inline-flex; align-items: center; gap: 5px; }
.legend-dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; }
.legend-buy { background: var(--up); }
.legend-sell { background: var(--down); }
.legend-flat { background: var(--flat); }
.legend-roll { background: var(--warn); }
.create-form .param-title { margin: 6px 0 4px; }
.date-range { display: grid; grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr); align-items: center; gap: 8px; }
.date-sep { font-size: 12px; color: var(--text-tertiary); }
.param-empty { padding: 10px 12px; border: 1px dashed var(--border); border-radius: 8px; color: var(--text-tertiary); font-size: 12px; }
.field-hint { margin-top: 4px; font-size: 11px; color: var(--text-tertiary); }
.liquidity-notice { margin-top: 6px; }
.instrument-label { display: inline-flex; align-items: center; gap: 6px; }
.field-block { width: 100%; }
.field-error { margin-top: 4px; font-size: 11px; color: var(--danger, #f0304a); display: flex; align-items: center; gap: 8px; }
.scan-symbol-actions { display: flex; align-items: center; gap: 10px; margin-top: 6px; flex-wrap: wrap; }
.scan-param-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.scan-param-label { display: block; margin-bottom: 4px; font-size: 11px; color: var(--text-tertiary); }
.scan-grid-row { display: grid; grid-template-columns: 140px minmax(0, 1fr) auto; gap: 8px; align-items: center; margin-bottom: 6px; }
.scan-grid-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.confirm-body p { margin: 0 0 8px; font-size: 13px; }
.confirm-body .muted { color: var(--text-tertiary); font-size: 12px; }
.compare-table, .scan-table { overflow-x: auto; }
.compare-row, .scan-row { display: grid; gap: 8px; padding: 8px 4px; border-bottom: 1px solid var(--border); font-size: 12px; align-items: center; min-width: 620px; }
.compare-head, .scan-head { color: var(--text-tertiary); font-size: 11px; }
.scan-row { grid-template-columns: minmax(220px, 1.6fr) repeat(4, 1fr); }
.scan-hint { padding: 18px 0; color: var(--text-tertiary); font-size: 12px; }
@media (max-width: 1100px) { .metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
@media (max-width: 900px) { .layout { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 760px) {
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .summary-extra { margin-left: 0; }
  .summary-value { font-size: 13px; }
  .page-head { align-items: flex-start; flex-direction: column; gap: 8px; }
}
</style>
