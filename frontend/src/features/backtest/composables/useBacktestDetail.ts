/** 回测详情状态/加载/图表坐标（从 BacktestView 抽出）。
 *
 *  约束保持：路由参数唯一真相源；切换任务先清空（F-85）；报告/分页/权益
 *  `allSettled` 并发且单点失败不拖垮整页（F-27）；各请求序号丢弃旧响应；
 *  轮询静默，仅完成/状态变化才重载详情。
 */

import { computed, onBeforeUnmount, ref, watch, type Ref } from "vue";
import { backtestApi, type BacktestReport, type BacktestRunSummary, type BacktestTrade, type EquityPoint } from "../../../api/backtest";
import { marketApi, type BarRow } from "../../../api/market";
import type { StrategyStateEvent, StrategyKind, StrategyPlan, StrategyVersion } from "../../../api/strategies";
import { strategiesApi } from "../../../api/strategies";
import { BACKTEST_AUTO_EMPTY_CHART_TEXT, backtestUniverseHeader, chartSymbolUnion, runUniverseAuto, runUniversePolicy } from "../../../lib/backtestUniverse";
import { errorText } from "../../../lib/errors";
import { focusAround } from "../../../lib/kline_window";
import { isAutoPlan } from "../../../lib/rollingUniverse";
import { alignTradeTsToBar, locateTradeBar } from "../../../lib/trade_markers";
import { buildTradeMarkers } from "../lib/markers";
import { reportCost, rollSourceLabel } from "../lib/cost_display";
import { buildSelectedMeta } from "../lib/selected_meta";
import { CHART_INTERVAL_OPTIONS, fmtTime, isRunning } from "../lib/trade_display";
import { useBacktestUniverse } from "./useBacktestUniverse";

export function useBacktestDetail(options: {
  runId: Ref<string | undefined>;
  runs: Ref<BacktestRunSummary[]>;
  /** 扫描入口仅 admin 可见（后端仍 403 兜底）；非 admin 不做资格请求。 */
  isAdmin: Ref<boolean>;
}) {
  const { runId, runs, isAdmin } = options;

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
  const {
    timeline: universeTimeline,
    loading: universeLoading,
    error: universeError,
    notApplicable: universeNotApplicable,
    load: loadUniverseTimeline,
    reset: resetUniverseTimeline,
  } = useBacktestUniverse();
  /** 成交行点击后要定位的成交（品种 + 时间）；只在当前图表品种一致时生效。 */
  const tradeFocus = ref<{ symbol: string; ts: string } | null>(null);
  let _detailSeq = 0;
  let _chartSeq = 0;

  const tradePage = ref(1);
  const tradePageSize = ref(200);
  const tradeTotal = ref(0);
  const tradeItems = ref<BacktestTrade[]>([]);
  const tradesLoading = ref(false);
  const tradesError = ref<string | null>(null);
  let _tradeSeq = 0;

  let pollTimer: number | null = null;

  const detailMode = computed(() => Boolean(runId.value));
  const selectedMeta = computed(() => buildSelectedMeta(run.value, report.value));
  const costReport = computed(() => reportCost(report.value));

  /** 页头副标题跟随当前报告真实执行周期；列表页不预判具体周期，避免与摘要冲突。 */
  const pageSubtitle = computed(() => {
    if (!detailMode.value) return "用户策略多周期回测 · 换月校验";
    return `用户策略多周期回测 · 执行 ${selectedMeta.value.reportMeta.timeframe.executionText} · 换月校验`;
  });

  /** 权益空态区分“尚未完成”和“已完成但未保存曲线”，不能对已完成任务说完成后显示。 */
  const equityEmptyText = computed(() => {
    const status = run.value?.status;
    if (status === "PENDING" || status === "RUNNING") return "任务完成后显示权益曲线";
    return "该任务未保存权益曲线数据（历史任务或文件缺失）";
  });

  const equityNote = computed(
    () =>
      `执行周期 ${selectedMeta.value.reportMeta.timeframe.executionText} · 信号周期 ${selectedMeta.value.reportMeta.timeframe.signalIntervalsText} · 换月 ${selectedMeta.value.reportMeta.roll.shortText}`,
  );

  /** 自动跟踪任务：详情/过滤/扫描禁用/头部摘要均按显式模式字段判断；旧任务按手动。 */
  const autoRun = computed(() => runUniverseAuto(run.value, report.value));
  const autoPolicy = computed(() => runUniversePolicy(run.value, report.value));
  const universeHeader = computed(() => backtestUniverseHeader(run.value, universeTimeline.value, report.value));

  /** 图表品种：自动任务取“曾进入名单 ∪ 实际成交”；集合为空时不回退默认品种。 */
  const symbols = computed(() => {
    if (autoRun.value) return chartSymbolUnion(universeTimeline.value, allTrades.value);
    const universe = run.value?.universe ?? [];
    return universe.length ? universe : ["rb"];
  });
  const chartEmptyText = computed<string | null>(() => (autoRun.value && symbols.value.length === 0 ? BACKTEST_AUTO_EMPTY_CHART_TEXT : null));

  /** 图表实际显示品种：历史任务 universe 为空时 chartSymbol 可能尚未赋值，
   *  必须回退到当前显示的 symbols[0]。否则标记过滤条件为空，所有品种成交都会
   *  混画到同一张图（图表本身也按 symbols[0] 渲染）。 */
  const activeChartSymbol = computed(() => chartSymbol.value || symbols.value[0] || "");

  /** 扫描入口资格：按策略最新版本（current_version）是否为 IR/CODE 且 runnable 判定；
   *  LEGACY/不可运行版本不提供入口。扫描默认参数/schema/版本同样来自最新版本详情，
   *  报告只提供资金/风险/止损等默认值。 */
  const scanKind = ref<StrategyKind | null>(null);
  const scanStrategyVersion = ref<number | null>(null);
  const scanParams = ref<Record<string, unknown> | null>(null);
  const scanParamsSchema = ref<Record<string, unknown> | null>(null);
  /** IR 扫描固定使用最新版本 PLAN 的品种/周期；CODE 不需要。 */
  const scanPlan = ref<StrategyPlan | null>(null);
  let _scanSeq = 0;
  /** 自动跟踪策略/任务不提供参数扫描（按钮由视图禁用并常驻说明）。 */
  const scanAuto = computed(() => autoRun.value || isAutoPlan(scanPlan.value));

  function _resetScanKind() {
    _scanSeq += 1;
    scanKind.value = null;
    scanStrategyVersion.value = null;
    scanParams.value = null;
    scanParamsSchema.value = null;
    scanPlan.value = null;
  }

  /** current_version 优先；缺失时取最大版本号（扫描只面向最新版本）。 */
  function _latestStrategyVersion(currentVersion: number | null | undefined, versions: StrategyVersion[]): StrategyVersion | null {
    if (!versions.length) return null;
    if (currentVersion !== null && currentVersion !== undefined) {
      const current = versions.find((item) => item.version === currentVersion);
      if (current) return current;
    }
    return [...versions].sort((a, b) => b.version - a.version)[0] ?? null;
  }

  async function _resolveScanKind(currentRun: BacktestRunSummary) {
    const seq = ++_scanSeq;
    scanKind.value = null;
    scanStrategyVersion.value = null;
    scanParams.value = null;
    scanParamsSchema.value = null;
    scanPlan.value = null;
    if (!isAdmin.value) return;
    const strategyId = currentRun.strategy_id;
    if (!strategyId) return;
    try {
      const detail = await strategiesApi.get(strategyId);
      if (seq !== _scanSeq) return;
      const version = _latestStrategyVersion(detail.current_version, detail.versions ?? []);
      if (!version) return;
      const kind = version.kind ?? detail.kind ?? null;
      // 仅最新 IR/CODE 且可运行；LEGACY 只读，不提供扫描入口。
      if ((kind !== "IR" && kind !== "CODE") || version.runnable === false) return;
      // IR 必须提交与 PLAN 一致的品种/周期；缺少 PLAN 时 fail-closed，不提供入口。
      if (kind === "IR" && !version.plan) return;
      scanKind.value = kind;
      scanStrategyVersion.value = version.version;
      scanParams.value = version.params ?? null;
      scanParamsSchema.value = version.params_schema ?? null;
      scanPlan.value = version.plan ?? null;
    } catch {
      // 策略详情不可用或无权限：只读展示，不提供扫描。
      if (seq === _scanSeq) scanKind.value = null;
    }
  }

  const rollEvents = computed(() => report.value?.config.roll_events ?? []);

  /** 下拉选项以 universe 为准；点击成交时若品种不在 universe（脏数据/历史任务）也要能显示。 */
  const chartSymbolOptions = computed(() => {
    const list = [...symbols.value];
    if (chartSymbol.value && !list.includes(chartSymbol.value)) list.push(chartSymbol.value);
    return list.map((value) => ({ label: value, value }));
  });

  /** 买卖点：复用 S-07 的 bar 对齐（夜盘/跨周期不会吸附错 bar）。 */
  const markers = computed(() =>
    buildTradeMarkers({
      allTrades: allTrades.value,
      rollEvents: rollEvents.value,
      bars: bars.value,
      symbol: activeChartSymbol.value,
      rollSourceLabel,
    }),
  );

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
    return `所选成交时间 ${fmtTime(focus.ts)} 早于当前 K 线范围（最早 ${fmtTime(bars.value[0].ts)}），已定位到最近一根 K 线；可切换更长周期查看。`;
  });

  function clearDetail() {
    _detailSeq += 1;
    _tradeSeq += 1;
    _chartSeq += 1;
    _resetScanKind();
    resetUniverseTimeline();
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

  async function loadDetail() {
    if (!runId.value) return;
    const currentRunId = runId.value;
    const seq = ++_detailSeq;
    _resetScanKind();
    resetUniverseTimeline();
    detailLoading.value = true;
    detailError.value = null;
    chartError.value = null;
    // 重载当前任务/手动刷新不重置分页（切换任务时 selectRun 已重置到第 1 页）。
    const page = Math.max(1, tradePage.value);
    const offset = (page - 1) * tradePageSize.value;
    try {
      const runResp = await backtestApi.run(currentRunId);
      if (seq !== _detailSeq) return;
      run.value = runResp;

      // 报告/分页/权益并发；单点失败不拖垮整页（F-27）
      const [reportResult, tradesResult, equityResult] = await Promise.allSettled([
        backtestApi.report(currentRunId),
        backtestApi.trades(currentRunId, offset, tradePageSize.value),
        backtestApi.equity(currentRunId, 2000),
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

      // 报告已落定后再判定扫描资格；不阻塞详情首屏。
      void _resolveScanKind(runResp);

      const runAuto = runUniverseAuto(runResp, report.value);
      if (runAuto && !["PENDING", "RUNNING", "FAILED"].includes(String(runResp.status ?? ""))) {
        await loadUniverseTimeline(currentRunId, { fallbackPolicy: runUniversePolicy(runResp, report.value) });
        if (seq !== _detailSeq) return;
      }
      if (runAuto) {
        const autoSymbols = chartSymbolUnion(universeTimeline.value, allTrades.value);
        if (!autoSymbols.includes(chartSymbol.value)) chartSymbol.value = autoSymbols[0] ?? "";
        if (autoSymbols.length === 0) bars.value = [];
        if (detailTab.value === "chart" && activeChartSymbol.value) await loadChart();
      } else {
        const universe = runResp.universe ?? [];
        if (universe.length && !universe.includes(chartSymbol.value)) {
          chartSymbol.value = universe[0];
        } else if (!universe.length && !chartSymbol.value) {
          // 历史任务无 universe：图表/标记按 symbols[0] 回退，下拉也同步选中，
          // 避免图表已画 rb 而下拉仍为空。
          chartSymbol.value = symbols.value[0] ?? "";
        }
        if (detailTab.value === "chart") await loadChart();
      }
    } catch (e) {
      if (seq !== _detailSeq) return;
      detailError.value = errorText(e, "回测详情加载失败");
    } finally {
      if (seq === _detailSeq) detailLoading.value = false;
    }
  }

  async function loadTradePage(page: number) {
    if (!runId.value) return;
    const currentRunId = runId.value;
    const seq = ++_tradeSeq;
    tradesLoading.value = true;
    tradesError.value = null;
    const offset = Math.max(0, (page - 1) * tradePageSize.value);
    try {
      const resp = await backtestApi.trades(currentRunId, offset, tradePageSize.value);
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

  function onTradePageChange(page: number) {
    tradePage.value = page;
    void loadTradePage(page);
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

  /** 状态时间线条目 → 切 K 线 tab 并按品种/周期定位（信号用 bar 闭合时间）。 */
  async function locateTimelineEvent(event: StrategyStateEvent) {
    if (!event.symbol) return;
    const ts = event.bar_close_ts ?? event.ts;
    if (!ts) return;
    const timeframe = event.timeframe ?? "";
    const intervalChanged = Boolean(timeframe) && CHART_INTERVAL_OPTIONS.some((item) => item.value === timeframe);
    if (intervalChanged) chartInterval.value = timeframe;
    const symbolChanged = chartSymbol.value !== event.symbol;
    chartSymbol.value = event.symbol;
    tradeFocus.value = { symbol: event.symbol, ts };
    detailTab.value = "chart";
    if (symbolChanged || intervalChanged || bars.value.length === 0 || alignTradeTsToBar(bars.value, ts) === null) {
      bars.value = [];
      await loadChart();
    }
  }

  /** 成交/时间线定位时按目标时间取附近历史页；不能只取尾部 5000 根，
   *  否则 11 月成交会被误判为“早于当前 K 线范围”。`around` 由后端按 bar 序号
   *  居中，保证大周期也能看到成交之后的 K 线。 */
  function _focusPageAround(): string | null {
    const focus = tradeFocus.value;
    if (!focus || focus.symbol !== activeChartSymbol.value) return null;
    return focusAround(focus.ts);
  }

  async function loadChart() {
    const symbol = activeChartSymbol.value;
    if (!symbol) return;
    const seq = ++_chartSeq;
    chartLoading.value = true;
    chartError.value = null;
    try {
      const resp = await marketApi.bars(symbol, chartInterval.value, 5000, undefined, _focusPageAround() ?? undefined);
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
    if (symbolChanged || bars.value.length === 0 || alignTradeTsToBar(bars.value, trade.ts) === null) {
      // 旧品种 bars 不能继续显示在新品种标题下；目标不在当前范围时按 before 重载附近页。
      bars.value = [];
      await loadChart();
    }
  }

  /** 顶部刷新：列表与当前详情一起重载；仅手动触发，轮询仍走静默路径。 */
  function startPolling(refreshRuns: (options?: { silent?: boolean }) => Promise<void>) {
    pollTimer = window.setInterval(async () => {
      await refreshRuns({ silent: true });
      const current = runId.value;
      if (!current) return;
      const item = runs.value.find((row) => row.run_id === current);
      if (!item) return;
      const previousStatus = run.value?.status;
      run.value = item;
      if (isRunning(item) && detailTab.value !== "chart") {
        try {
          const eq = await backtestApi.equity(current, 2000);
          if (runId.value === current) {
            equity.value = eq.points;
          }
        } catch {
          // 轮询权益失败不影响主流程
        }
      } else if (previousStatus && previousStatus !== item.status) {
        await loadDetail();
      }
    }, 2500);
  }

  function stopPolling() {
    if (pollTimer !== null) window.clearInterval(pollTimer);
    pollTimer = null;
  }

  /** 逐日名单加载失败后重试；成功后同步图表品种并集与当前 K 线。 */
  async function retryUniverse(): Promise<void> {
    if (!run.value) return;
    const currentRunId = run.value.run_id;
    await loadUniverseTimeline(currentRunId, { fallbackPolicy: runUniversePolicy(run.value, report.value) });
    if (!run.value || run.value.run_id !== currentRunId) return;
    const autoSymbols = chartSymbolUnion(universeTimeline.value, allTrades.value);
    if (!autoSymbols.includes(chartSymbol.value)) chartSymbol.value = autoSymbols[0] ?? "";
    if (autoSymbols.length === 0) bars.value = [];
    if (detailTab.value === "chart" && activeChartSymbol.value) await loadChart();
  }

  onBeforeUnmount(stopPolling);

  /** 路由参数是详情选择的唯一入口：push 后（或直接打开详情 URL）加载对应任务；
   *  切换任务先清空，旧标题/指标/曲线绝不冒充新任务（F-85）。 */
  watch(
    runId,
    (id) => {
      tradePage.value = 1;
      clearDetail();
      if (id) void loadDetail();
    },
    { immediate: true },
  );

  /** 登录/角色信息晚于详情加载时补一次扫描资格判定；降级为普通用户立即隐藏。 */
  watch(isAdmin, (admin) => {
    if (admin && run.value) void _resolveScanKind(run.value);
    else if (!admin) _resetScanKind();
  });

  return {
    run,
    report,
    allTrades,
    equity,
    bars,
    chartSymbol,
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
    autoPolicy,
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
    clearDetail,
    loadTradePage,
    onTradePageChange,
    onTradePageSize,
    onTabChange,
    locateTimelineEvent,
    loadChart,
    onChartSymbolChange,
    onChartIntervalChange,
    openTradeOnChart,
    startPolling,
    stopPolling,
    retryUniverse,
  };
}
