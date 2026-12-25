/** 回测工作台（S-09 / W12-C1）：列表 / 详情分离、schema 参数表单、分页成交、K 线买卖点。 * * 关键约束（拆分后仍由本视图/子模块共同守住）： * - `/backtest`
只渲染任务列表；`/backtest/:runId` 为详情路由（props 驱动同一组件）， * 列表点击 push 详情、详情页可返回列表，避免复制加载/轮询/图表逻辑； * - 列表默认
`scope=mine`（admin 也不混显他人，C16）；admin 可切“全部/指定用户”； * - 例行轮询（2.5s）静默：不置 loading、不抢焦点；首次/手动刷新才显示 spinner； * -
详情异步加载使用序号丢弃旧响应（F-85）；分页成交走 C17，K 线标记用报告全量成交； * - 成交行可点击：切 K 线 Tab、按成交品种加载并定位视窗；成交早于 bar
范围时定位最近 * 首根并提示（locateTradeBar），标记仍只画在真实 bar 上； * - 新建弹窗 620 单列，品种用适当性分组树（50 万/10 万门槛 + 散户可做 + 数据不足， *
散户组高/中评级默认选，B7/R-21），参数按版本 schema 渲染表单（禁止手写 JSON）； * 错误显示在弹窗内（V20）。 * -
R-11.3：新建可选起止日期（YYYY-MM-DD，含起止），逆序阻止提交并中文提示； * 列表/详情只展示后端实际 `start_date/end_date` 的完整日期，缺失 `--`； * -
R-11.5（Q12=A）：详情顶部摘要条只保留总收益/回撤/夏普/胜率/交易数一行主指标， * 换月等次要信息收进 tooltip；原 6 张指标卡保留（`.metric` 结构与数量不变）。 */
<script setup lang="ts">
import { computed, onMounted, ref, toRef } from "vue";
import { useRouter } from "vue-router";
import { NAlert, NButton, NCard, NEmpty, NSpace, NSpin, NTabPane, NTabs, useMessage } from "naive-ui";
import { backtestApi, type BacktestRunSummary } from "../../api/backtest";
import { errorText } from "../../lib/errors";
import { intervalLabelFromMinutes } from "./scan";
import { buildReportExport, buildTradesCsv } from "./lib/export";
import "./backtest.css";
import BacktestCancelModal from "./components/BacktestCancelModal.vue";
import BacktestChartTab from "./components/BacktestChartTab.vue";
import BacktestCompareModal from "./components/BacktestCompareModal.vue";
import BacktestCostBlock from "./components/BacktestCostBlock.vue";
import BacktestCreateModal from "./components/BacktestCreateModal.vue";
import BacktestDetailHeader from "./components/BacktestDetailHeader.vue";
import BacktestEquityChart from "./components/BacktestEquityChart.vue";
import BacktestRollEvents from "./components/BacktestRollEvents.vue";
import BacktestRunList from "./components/BacktestRunList.vue";
import BacktestTradesTable from "./components/BacktestTradesTable.vue";
import ScanModal from "./ScanModal.vue";
import BacktestTimeline from "../../components/BacktestTimeline.vue";
import BacktestUniverseTimeline from "./components/BacktestUniverseTimeline.vue";
import { useBacktestCreate } from "./composables/useBacktestCreate";
import { useBacktestDetail } from "./composables/useBacktestDetail";
import { useBacktestCompare } from "./composables/useBacktestCompare";
import { useBacktestList } from "./composables/useBacktestList";
import { isRunning } from "./lib/trade_display";
import { ROLLING_SCAN_DISABLED_TEXT, staticUniverseSymbols } from "../../lib/rollingUniverse";
import { useAuthStore } from "../../stores/auth";

/** 列表/详情共用同一组件：`/backtest` 为列表页，`/backtest/:runId` 为详情页
 *  （路由 props 驱动）。这样加载、轮询、导出、K 线等业务逻辑只保留一份。 */
const props = defineProps<{ runId?: string }>();
const router = useRouter();

const message = useMessage();
const auth = useAuthStore();
const isAdmin = computed(() => auth.user?.role === "admin");

const { runs, loading, listError, scope, ownerId, scopeOptions, ownerOptions, refreshRuns, loadAdminUsers, onScopeChange, onOwnerChange } =
  useBacktestList(isAdmin);

const {
  run,
  report,
  allTrades,
  equity,
  bars,
  chartInterval,
  detailLoading,
  detailError,
  detailTab,
  chartLoading,
  chartError,
  tradePage,
  tradePageSize,
  tradeTotal,
  tradeItems,
  tradesLoading,
  tradesError,
  detailMode,
  selectedMeta,
  costReport,
  pageSubtitle,
  equityEmptyText,
  equityNote,
  symbols,
  chartEmptyText,
  autoRun,
  universeTimeline,
  universeLoading,
  universeError,
  universeNotApplicable,
  universeHeader,
  activeChartSymbol,
  scanKind,
  scanAuto,
  scanStrategyVersion,
  scanParams,
  scanParamsSchema,
  scanPlan,
  rollEvents,
  chartSymbolOptions,
  markers,
  focusTs,
  tradeRangeNotice,
  loadDetail,
  loadTradePage,
  onTradePageChange,
  onTradePageSize,
  onTabChange,
  locateTimelineEvent,
  onChartSymbolChange,
  onChartIntervalChange,
  openTradeOnChart,
  startPolling,
  retryUniverse,
} = useBacktestDetail({ runId: toRef(props, "runId"), runs, isAdmin });

const {
  createOpen,
  creating,
  createError,
  createForm,
  createDateError,
  autoMode,
  autoPolicy,
  autoDateMissing,
  strategies,
  strategiesLoading,
  strategiesError,
  strategyOptions,
  createFields,
  instruments,
  instrumentsLoading,
  instrumentsError,
  liquidityMeta,
  openCreate,
  loadInstruments,
  onStrategyChange,
  replaceForm,
  setParam,
  onStartDateChange,
  onEndDateChange,
  submitCreate,
} = useBacktestCreate({ refreshRuns });

/** 当前详情由路由参数唯一决定，避免 ref 与 URL 两个真相源。 */
const selectedRunId = computed(() => props.runId ?? null);

const cancelTarget = ref<BacktestRunSummary | null>(null);
const cancelOpen = ref(false);
const cancelling = ref(false);

const { compareIds, compareOpen, compareLoading, compareError, compareReports, toggleCompare, openCompare } = useBacktestCompare(runs);

const scanOpen = ref(false);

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

function askCancel(item: BacktestRunSummary) {
  cancelTarget.value = item;
  cancelOpen.value = true;
}

function closeCancel() {
  if (cancelling.value) return;
  cancelOpen.value = false;
  cancelTarget.value = null;
}

function onCancelShow(value: boolean) {
  // 与旧 v-model 行为一致：遮罩/ESC 只关闭弹窗，不清空 target；按钮“保留任务”才清理。
  if (!value && !cancelling.value) cancelOpen.value = false;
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
  const payload = buildReportExport(run.value, report.value, allTrades.value, equity.value);
  download(payload.filename, payload.content, payload.type);
}

function exportTradesCsv() {
  if (!run.value) return;
  const payload = buildTradesCsv(run.value, allTrades.value);
  download(payload.filename, payload.content, payload.type);
}

/** 扫描入口：admin + 策略最新版本为 IR/CODE 且可运行（LEGACY 不扫描）。 */
const canScan = computed(() => isAdmin.value && Boolean(report.value) && (scanKind.value === "IR" || scanKind.value === "CODE"));
/** 自动跟踪策略扫描按钮可见但禁用，旁边常驻说明；不打开弹窗、不发请求。 */
const scanDisabledReason = computed(() => (canScan.value && scanAuto.value ? ROLLING_SCAN_DISABLED_TEXT : null));

function openScan() {
  // F-28：只对 admin 开放；普通用户不应看到入口（后端 POST /api/backtest/scan 仍以 403 兜底）。
  if (!canScan.value || scanDisabledReason.value || !run.value) return;
  scanOpen.value = true;
  // 品种树复用市场 instruments；未加载时打开弹窗即拉取，避免空白选择器。
  if (instruments.value.length === 0 && !instrumentsLoading.value) void loadInstruments();
}

/** 扫描弹窗默认值：CODE 周期/资金/风险/止损取当前报告，参数/schema/版本取策略最新版本；
 *  IR 的品种/周期必须取最新版本 PLAN（只读提交），不能沿用历史报告。 */
const scanDefaults = computed(() => {
  const cfg = report.value?.config ?? {};
  const signals = Array.isArray(cfg.signal_intervals) ? cfg.signal_intervals : [];
  const codeSignalInterval = signals[0] ?? intervalLabelFromMinutes(run.value?.interval_minutes ?? null) ?? "day";
  const codeExecutionInterval = typeof cfg.execution_interval === "string" && cfg.execution_interval ? cfg.execution_interval : codeSignalInterval;

  const isIr = scanKind.value === "IR";
  const plan = scanPlan.value;
  const planSignals = plan?.timeframes?.evaluation ?? [];
  const planExecution = plan?.timeframes?.execution ?? "";
  const signalIntervals = isIr ? planSignals : [codeSignalInterval];

  return {
    strategyId: run.value?.strategy_id ?? "",
    strategyVersion: scanStrategyVersion.value ?? 0,
    /** 最新版本类型；IR 时弹窗隐藏复权、锁定 PLAN 品种/周期并强制 roll_adjust=none。 */
    strategyKind: scanKind.value,
    symbols: isIr ? staticUniverseSymbols(plan?.universe) : (run.value?.universe ?? []),
    signalInterval: isIr ? (planSignals[0] ?? codeSignalInterval) : codeSignalInterval,
    signalIntervals,
    executionInterval: isIr ? planExecution || codeExecutionInterval : codeExecutionInterval,
    params: scanParams.value,
    paramsSchema: scanParamsSchema.value,
    capital: String(cfg.initial_capital ?? "1000000"),
    riskPct: String(cfg.risk_per_trade_pct ?? "0.01"),
    stopMultiplier: String(cfg.stop_multiplier ?? "2"),
  };
});

onMounted(async () => {
  await Promise.all([refreshRuns(), isAdmin.value ? loadAdminUsers() : Promise.resolve()]);
  // 例行轮询静默（V14）：无 spinner/布局位移
  startPolling(refreshRuns);
});
</script>

<template>
  <div class="backtest">
    <div class="page-head">
      <div class="head-left">
        <n-button v-if="detailMode" size="small" quaternary data-testid="backtest-back" @click="backToList"> ← 回测列表 </n-button>
        <div>
          <div class="page-title">{{ detailMode ? "回测详情" : "回测" }}</div>
          <div class="page-sub">{{ pageSubtitle }}</div>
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
      <BacktestRunList
        :runs="runs"
        :loading="loading"
        :is-admin="isAdmin"
        :scope="scope"
        :scope-options="scopeOptions"
        :owner-id="ownerId"
        :owner-options="ownerOptions"
        :selected-run-id="selectedRunId"
        :compare-ids="compareIds"
        @open-run="openRun"
        @cancel="askCancel"
        @toggle-compare="toggleCompare"
        @scope-change="onScopeChange"
        @owner-change="onOwnerChange"
      />

      <n-card v-if="detailMode" class="detail-card" data-testid="backtest-detail-card">
        <div v-if="!run && !detailLoading && !detailError" class="empty-block">
          <n-empty description="任务不存在或无权访问" />
        </div>
        <n-spin v-else :show="detailLoading">
          <!-- 详情首包失败（run=null）也必须露出错误与重试，不能被空态吞掉 -->
          <n-alert v-if="detailError" type="error" :bordered="false" class="page-alert" data-testid="backtest-detail-error">
            <div class="alert-row">
              <span>{{ detailError }}</span>
              <n-button size="tiny" tertiary data-testid="backtest-detail-retry" @click="loadDetail">重试</n-button>
            </div>
          </n-alert>
          <template v-if="run">
            <BacktestDetailHeader
              :run="run"
              :report="report"
              :all-trades="allTrades"
              :selected-meta="selectedMeta"
              :can-scan="canScan"
              :running="isRunning(run)"
              :auto-universe="autoRun"
              :auto-summary-text="universeHeader.text"
              :scan-disabled-reason="scanDisabledReason"
              @export-report="exportReport"
              @export-csv="exportTradesCsv"
              @scan="openScan"
              @cancel="askCancel(run)"
            >
              <template #cost>
                <BacktestCostBlock v-if="report" :cost="costReport" />
              </template>
            </BacktestDetailHeader>

            <BacktestUniverseTimeline
              v-if="autoRun"
              :run="run"
              :timeline="universeTimeline"
              :loading="universeLoading"
              :error="universeError"
              :not-applicable="universeNotApplicable"
              @retry="retryUniverse"
            />

            <BacktestEquityChart :equity="equity" :empty-text="equityEmptyText" :note="equityNote" />

            <n-tabs :value="detailTab" type="line" class="detail-tabs" @update:value="onTabChange">
              <n-tab-pane name="trades" tab="交易明细">
                <BacktestTradesTable
                  :items="tradeItems"
                  :total="tradeTotal"
                  :loading="tradesLoading"
                  :error="tradesError"
                  :page="tradePage"
                  :page-size="tradePageSize"
                  @update:page="onTradePageChange"
                  @update:page-size="onTradePageSize"
                  @open-trade="openTradeOnChart"
                  @retry="loadTradePage"
                />
              </n-tab-pane>

              <n-tab-pane name="timeline" tab="状态时间线">
                <backtest-timeline :run-id="run.run_id" :report="report" :symbols="symbols" @locate="locateTimelineEvent" />
              </n-tab-pane>

              <n-tab-pane name="chart" tab="K 线买卖点">
                <BacktestChartTab
                  :bars="bars"
                  :symbol="activeChartSymbol"
                  :interval="chartInterval"
                  :markers="markers"
                  :focus-ts="focusTs"
                  :trade-range-notice="tradeRangeNotice"
                  :error="chartError"
                  :loading="chartLoading"
                  :symbol-options="chartSymbolOptions"
                  :empty-text="chartEmptyText"
                  @symbol-change="onChartSymbolChange"
                  @interval-change="onChartIntervalChange"
                />
              </n-tab-pane>
            </n-tabs>

            <BacktestRollEvents :events="rollEvents" />
          </template>
          <!-- 首包请求进行中：保持占位，不闪“选择左侧任务”空态 -->
          <div v-else-if="!detailError" class="detail-loading-placeholder" />
        </n-spin>
      </n-card>
    </div>

    <BacktestCreateModal
      :show="createOpen"
      :creating="creating"
      :error="createError"
      :form="createForm"
      :strategy-options="strategyOptions"
      :create-fields="createFields"
      :strategies="strategies"
      :strategies-loading="strategiesLoading"
      :strategies-error="strategiesError"
      :instruments="instruments"
      :instruments-loading="instrumentsLoading"
      :instruments-error="instrumentsError"
      :liquidity-meta="liquidityMeta"
      :create-date-error="createDateError"
      :auto-mode="autoMode"
      :auto-policy="autoPolicy"
      :auto-date-missing="autoDateMissing"
      @update:show="createOpen = $event"
      @submit="submitCreate"
      @strategy-change="onStrategyChange"
      @update:form="replaceForm"
      @start-date-change="onStartDateChange"
      @end-date-change="onEndDateChange"
      @retry-instruments="loadInstruments"
      @set-param="setParam"
    />

    <BacktestCancelModal
      :show="cancelOpen"
      :target="cancelTarget"
      :cancelling="cancelling"
      @update:show="onCancelShow"
      @close="closeCancel"
      @confirm="confirmCancel"
    />

    <BacktestCompareModal :show="compareOpen" :loading="compareLoading" :error="compareError" :reports="compareReports" @update:show="compareOpen = $event" />

    <ScanModal
      v-model:show="scanOpen"
      :strategy-id="scanDefaults.strategyId"
      :strategy-version="scanDefaults.strategyVersion"
      :strategy-kind="scanDefaults.strategyKind"
      :default-symbols="scanDefaults.symbols"
      :default-signal-interval="scanDefaults.signalInterval"
      :default-signal-intervals="scanDefaults.signalIntervals"
      :default-execution-interval="scanDefaults.executionInterval"
      :scan-params="scanDefaults.params"
      :scan-params-schema="scanDefaults.paramsSchema"
      :default-capital="scanDefaults.capital"
      :default-risk-pct="scanDefaults.riskPct"
      :default-stop-multiplier="scanDefaults.stopMultiplier"
      :instruments="instruments"
      :liquidity-meta="liquidityMeta"
      :instruments-loading="instrumentsLoading"
      :instruments-error="instrumentsError"
      @retry-instruments="loadInstruments"
    />
  </div>
</template>

<style scoped>
.backtest {
  padding: 4px 0 24px;
}
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.head-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.page-title {
  font-size: var(--page-title-size);
  font-weight: 600;
}
.page-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.layout {
  display: grid;
  grid-template-columns: var(--col-rail) minmax(0, 1fr);
  gap: var(--page-gap);
}
.layout.list-only {
  grid-template-columns: minmax(0, 1fr);
}
.list-card,
.detail-card {
  min-height: 560px;
}
.detail-tabs {
  margin-top: 16px;
}
.detail-loading-placeholder {
  min-height: 200px;
}
@media (max-width: 900px) {
  .layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 760px) {
  .page-head {
    align-items: flex-start;
    flex-direction: column;
    gap: 8px;
  }
}
</style>
