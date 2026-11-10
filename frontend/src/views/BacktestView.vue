<script setup lang="ts">
/** 回测工作台（M4-C2）：任务列表 / 用户策略多周期回测 / 报告与 K 线标注。 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import * as echarts from "echarts";
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import {
  backtestApi,
  type BacktestReport,
  type BacktestRunSummary,
  type BacktestTrade,
  type EquityPoint,
  type ScanResult,
} from "../api/backtest";
import { marketApi, type BarRow } from "../api/market";
import { strategiesApi, type StrategyBrief, type StrategyDetail } from "../api/strategies";
import { backtestStatusLabel } from "../lib/status_text";
import { errorText } from "../lib/errors";
import KLineChart from "../components/KLineChart.vue";

const message = useMessage();
const runs = ref<BacktestRunSummary[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
const selectedRunId = ref<string | null>(null);
const run = ref<BacktestRunSummary | null>(null);
const report = ref<BacktestReport | null>(null);
const trades = ref<BacktestTrade[]>([]);
const equity = ref<EquityPoint[]>([]);
const bars = ref<BarRow[]>([]);
const chartSymbol = ref("");
const chartInterval = ref("day");
const detailLoading = ref(false);
const compareIds = ref<string[]>([]);
const compareOpen = ref(false);
const compareLoading = ref(false);
const compareReports = ref<{ run: BacktestRunSummary; report: BacktestReport | null }[]>([]);
const scanOpen = ref(false);
const scanLoading = ref(false);
const scanResults = ref<ScanResult[]>([]);
const scanGrid = ref<Record<string, string[]>>({});
const scanForm = reactive({
  symbols: "rb",
  interval: "day",
  params: "{}",
  grid: '{"fast_window": [5, 10, 20]}',
  capital: "1000000",
  riskPct: "0.01",
  stopMultiplier: "2",
});
const equityDom = ref<HTMLDivElement | null>(null);
let equityChart: echarts.ECharts | null = null;
let pollTimer: number | null = null;

const strategies = ref<StrategyBrief[]>([]);
const strategyDetail = ref<StrategyDetail | null>(null);
const strategyOptions = computed(() => [
  { label: "内置趋势策略（TREND_ATR）", value: "" },
  ...strategies.value.map((item) => ({ label: `${item.name || item.strategy_id}`, value: item.strategy_id })),
]);
const versionOptions = computed(() =>
  (strategyDetail.value?.versions ?? []).map((item) => ({
    label: `v${item.version}${item.changelog ? ` · ${item.changelog}` : ""}`,
    value: item.version,
  })),
);

const createOpen = ref(false);
const createForm = reactive({
  strategyId: "",
  version: 1,
  symbols: "rb",
  signalIntervals: "15m,60m",
  executionInterval: "1m",
  interval: "day",
  capital: "1000000",
  riskPct: "0.01",
  stopMultiplier: "2",
  params: "{}",
});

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

const symbols = computed(() => {
  const universe = run.value?.universe ?? [];
  return universe.length ? universe : ["rb"];
});

const isBuiltinRun = computed(() => run.value?.strategy_id === "TREND_ATR");

const compareRows = computed(() => {
  const rows = compareReports.value;
  const val = (report: BacktestReport | null, key: string) => {
    if (!report) return "-";
    const value = report.metrics[key];
    return value === undefined ? "-" : String(value);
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

function reportValueMissing(report: BacktestReport | null, key: string): boolean {
  return !report || report.metrics[key] === undefined || report.metrics[key] === null;
}

const statusType = (status: string): "default" | "success" | "warning" | "error" | "info" => {
  if (status === "SUCCEEDED") return "success";
  if (status === "RUNNING" || status === "PENDING") return "warning";
  if (status === "FAILED") return "error";
  return "default";
};

function fmtTime(value: string | null | undefined): string {
  if (!value) return "-";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtNum(value: string | number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || value === "") return "-";
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString("zh-CN", { maximumFractionDigits: digits }) : String(value);
}

function metricClass(value: string | number | undefined): string {
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "";
  return n > 0 ? "text-up" : "text-down";
}

function offsetLabel(offset: string): string {
  return offset === "OPEN" ? "开" : "平";
}

function sideLabel(direction: string): string {
  return direction === "LONG" ? "多" : "空";
}

function intervalFromMinutes(minutes: number): string {
  if (minutes === 1440) return "day";
  if (minutes === 240) return "4h";
  if (minutes === 60) return "60m";
  return `${minutes}m`;
}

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
  try {
    const rows: { run: BacktestRunSummary; report: BacktestReport | null }[] = [];
    for (const runId of compareIds.value) {
      const summary = runs.value.find((item) => item.run_id === runId);
      if (!summary) continue;
      const resp = await backtestApi.report(runId);
      rows.push({ run: summary, report: resp.report });
    }
    compareReports.value = rows;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    compareLoading.value = false;
  }
}

function openScan() {
  if (!run.value || !isBuiltinRun.value) return;
  scanForm.symbols = (run.value.universe ?? []).join(",");
  scanForm.interval = intervalFromMinutes(run.value.interval_minutes);
  scanForm.params = JSON.stringify(report.value?.config?.params ?? {}, null, 2);
  scanForm.grid = '{"fast_window": [5, 10, 20]}';
  scanForm.capital = String(report.value?.config?.initial_capital ?? "1000000");
  scanForm.riskPct = String(report.value?.config?.risk_per_trade_pct ?? "0.01");
  scanForm.stopMultiplier = "2";
  scanResults.value = [];
  scanGrid.value = {};
  error.value = null;
  scanOpen.value = true;
}

async function submitScan() {
  error.value = null;
  try {
    const grid = parseJson(scanForm.grid) as Record<string, unknown>;
    if (!Object.keys(grid).length) throw new Error("扫描参数不能为空");
    const payload = {
      symbols: splitList(scanForm.symbols),
      interval: scanForm.interval,
      params: parseJson(scanForm.params),
      initial_capital: scanForm.capital,
      risk_per_trade_pct: scanForm.riskPct,
      stop_multiplier: scanForm.stopMultiplier,
      grid,
    };
    scanLoading.value = true;
    const result = await backtestApi.scan(payload as never);
    scanGrid.value = result.grid;
    scanResults.value = result.results;
    message.success(`扫描完成：${result.results.length} 组参数`);
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    scanLoading.value = false;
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
    JSON.stringify({ run: run.value, report: report.value, trades: trades.value, equity: equity.value }, null, 2),
    "application/json",
  );
}

function exportTradesCsv() {
  if (!run.value) return;
  const head = ["ts", "symbol", "contract", "direction", "offset", "quantity", "price", "commission", "pnl"];
  const quote = (value: string | null) => `"${String(value ?? "").replaceAll('"', '""')}"`;
  const lines = [head.join(",")];
  for (const trade of trades.value) {
    lines.push(head.map((key) => quote(String(trade[key as keyof BacktestTrade] ?? ""))).join(","));
  }
  download(`${run.value.run_id}-trades.csv`, `\uFEFF${lines.join("\n")}`, "text/csv;charset=utf-8");
}

/* ---------------- 列表 / 新建 ---------------- */

async function refreshRuns() {
  loading.value = true;
  try {
    runs.value = (await backtestApi.runs()).runs;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

async function loadStrategies() {
  try {
    strategies.value = (await strategiesApi.list()).strategies;
  } catch {
    strategies.value = [];
  }
}

async function onStrategyChange(value: string) {
  strategyDetail.value = null;
  createForm.strategyId = value;
  if (!value) return;
  try {
    strategyDetail.value = await strategiesApi.get(value);
    const latest = strategyDetail.value.versions[strategyDetail.value.versions.length - 1];
    createForm.version = latest?.version ?? 1;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

function openCreate() {
  createForm.strategyId = "";
  createForm.version = 1;
  createForm.symbols = "rb";
  createForm.signalIntervals = "15m,60m";
  createForm.executionInterval = "1m";
  createForm.interval = "day";
  createForm.capital = "1000000";
  createForm.riskPct = "0.01";
  createForm.stopMultiplier = "2";
  createForm.params = "{}";
  strategyDetail.value = null;
  error.value = null;
  createOpen.value = true;
}

function parseJson(text: string): Record<string, unknown> {
  if (!text.trim()) return {};
  try {
    const value = JSON.parse(text) as unknown;
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("必须是 JSON 对象");
    return value as Record<string, unknown>;
  } catch (e) {
    throw new Error(`参数 JSON 解析失败：${e instanceof Error ? e.message : String(e)}`);
  }
}

function splitList(text: string): string[] {
  return text
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

async function submitCreate() {
  error.value = null;
  try {
    const payload: Record<string, unknown> = {
      symbols: splitList(createForm.symbols),
      initial_capital: createForm.capital,
      params: parseJson(createForm.params),
      risk_per_trade_pct: createForm.riskPct,
      stop_multiplier: createForm.stopMultiplier,
    };
    if (createForm.strategyId) {
      payload.strategy_id = createForm.strategyId;
      payload.strategy_version = createForm.version;
      payload.signal_intervals = splitList(createForm.signalIntervals);
      payload.execution_interval = createForm.executionInterval;
    } else {
      payload.interval = createForm.interval;
    }
    const result = await backtestApi.create(payload as never);
    createOpen.value = false;
    message.success("回测任务已提交");
    await refreshRuns();
    await selectRun(result.run_id);
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

/* ---------------- 详情 ---------------- */

async function selectRun(runId: string) {
  selectedRunId.value = runId;
  await loadDetail();
}

async function loadDetail() {
  if (!selectedRunId.value) return;
  detailLoading.value = true;
  try {
    run.value = await backtestApi.run(selectedRunId.value);
    const reportResp = await backtestApi.report(selectedRunId.value);
    report.value = reportResp.report;
    trades.value = reportResp.trades;
    if (run.value.universe.length && !run.value.universe.includes(chartSymbol.value)) {
      chartSymbol.value = run.value.universe[0];
    }
    const eq = await backtestApi.equity(selectedRunId.value, 2000);
    equity.value = eq.points;
    await loadChart();
    await nextTick();
    drawEquity();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    detailLoading.value = false;
  }
}

const chartIntervalOptions = [
  { label: "日线", value: "day" },
  { label: "60m", value: "60m" },
  { label: "15m", value: "15m" },
  { label: "1m", value: "1m" },
];

async function loadChart() {
  const symbol = chartSymbol.value || symbols.value[0];
  if (!symbol) return;
  try {
    const resp = await marketApi.bars(symbol, chartInterval.value, 5000);
    bars.value = resp.bars;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
    bars.value = [];
  }
}

/** 把成交时间映射到图表周期 bar 起点，便于在 K 线上定位。 */
function bucketTs(ts: string, interval: string): string {
  const d = new Date(ts);
  if (interval === "day") {
    return new Date(d.getFullYear(), d.getMonth(), d.getDate()).toISOString();
  }
  if (interval.endsWith("h")) {
    const h = Number(interval.slice(0, -1));
    d.setMinutes(0, 0, 0);
    d.setHours(Math.floor(d.getHours() / h) * h);
    return d.toISOString();
  }
  const m = Number(interval.replace("m", ""));
  d.setSeconds(0, 0);
  d.setMinutes(Math.floor(d.getMinutes() / m) * m);
  return d.toISOString();
}

const rollEvents = computed(() => report.value?.config.roll_events ?? []);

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

const markers = computed(() => {
  const barSet = new Set(bars.value.map((b) => new Date(b.ts).getTime()));
  const tradeMarkers = trades.value
    .filter((trade) => !chartSymbol.value || trade.symbol === chartSymbol.value)
    .map((trade) => {
      const ts = bucketTs(trade.ts, chartInterval.value);
      return {
      ts,
      price: trade.price,
      side: trade.direction,
      offset: trade.offset,
      contract: trade.contract,
      pnl: trade.pnl,
        reason: trade.offset === "OPEN" ? "开仓" : "平仓",
        label: trade.offset === "OPEN" ? (trade.direction === "LONG" ? "B" : "S") : "平",
      };
    });
  const rollMarkers = (report.value?.config.roll_events ?? [])
    .filter((event) => event.symbol === chartSymbol.value)
    .map((event) => ({
      ts: bucketTs(event.ts, chartInterval.value),
      price: event.old_price,
      side: "ROLL",
      offset: "ROLL",
      contract: `${event.old_contract}->${event.new_contract}`,
      pnl: null,
      reason: `${event.mapping_override ? "mapping 例外" : event.source === "tqsdk" ? "tqsdk 边界价" : "TDX"} 换月 ${event.old_contract} -> ${event.new_contract}`,
      label: event.mapping_override ? "例" : event.source === "tqsdk" ? "T" : "换",
    }));
  return [...tradeMarkers, ...rollMarkers].filter((marker) =>
    barSet.has(new Date(marker.ts).getTime()),
  );
});

const focusTs = computed(() => markers.value[0]?.ts ?? null);

async function cancelRun() {
  if (!selectedRunId.value) return;
  try {
    await backtestApi.cancel(selectedRunId.value);
    message.success("已提交取消");
    await refreshRuns();
    await loadDetail();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

/* ---------------- 权益曲线 ---------------- */

function drawEquity() {
  if (!equityDom.value) return;
  if (!equityChart) equityChart = echarts.init(equityDom.value);
  const points = equity.value.map((p) => [new Date(p.ts).getTime(), Number(p.equity)]);
  equityChart.setOption(
    {
      backgroundColor: "transparent",
      grid: { left: 64, right: 18, top: 20, bottom: 30 },
      tooltip: { trigger: "axis" },
      xAxis: {
        type: "time",
        axisLabel: { color: "#8a8f99", fontSize: 10 },
        axisLine: { lineStyle: { color: "#2a3441" } },
      },
      yAxis: {
        type: "value",
        scale: true,
        axisLabel: { color: "#8a8f99", fontSize: 10 },
        splitLine: { lineStyle: { color: "#232a35", type: "dashed" } },
      },
      series: [
        {
          type: "line",
          showSymbol: false,
          data: points,
          lineStyle: { width: 1.5, color: "#4c9aff" },
          areaStyle: { color: "rgba(76,154,255,0.12)" },
        },
      ],
    },
    true,
  );
  equityChart.resize();
}

function resizeEquity() {
  equityChart?.resize();
}

onMounted(async () => {
  await Promise.all([refreshRuns(), loadStrategies()]);
  pollTimer = window.setInterval(async () => {
    await refreshRuns();
    const current = selectedRunId.value;
    if (!current) return;
    const item = runs.value.find((row) => row.run_id === current);
    if (!item) return;
    const previousStatus = run.value?.status;
    run.value = item;
    if (["PENDING", "RUNNING"].includes(item.status)) {
      const eq = await backtestApi.equity(current, 2000);
      equity.value = eq.points;
      drawEquity();
    } else if (previousStatus && previousStatus !== item.status) {
      await loadDetail();
    }
  }, 2500);
  window.addEventListener("resize", resizeEquity);
});

onBeforeUnmount(() => {
  if (pollTimer !== null) window.clearInterval(pollTimer);
  window.removeEventListener("resize", resizeEquity);
  equityChart?.dispose();
  equityChart = null;
});
</script>

<template>
  <div class="backtest">
    <div class="page-head">
      <div>
        <div class="page-title">回测</div>
        <div class="page-sub">用户策略多周期回测 · 1m 执行 · L7/L8 换月</div>
      </div>
      <n-space>
        <n-button size="small" :disabled="compareIds.length < 2" @click="openCompare">对比{{ compareIds.length ? ` ${compareIds.length}` : "" }}</n-button>
        <n-button size="small" @click="refreshRuns">刷新</n-button>
        <n-button size="small" type="primary" @click="openCreate">新建回测</n-button>
      </n-space>
    </div>

    <n-alert v-if="error" type="error" closable class="page-alert" @close="error = null">
      <div class="alert-row">
        <span>{{ errorText(error) }}</span>
        <n-button size="tiny" tertiary data-testid="backtest-error-retry" @click="refreshRuns">重试</n-button>
      </div>
    </n-alert>

    <div class="layout">
      <n-card class="list-card" title="任务">
        <n-spin :show="loading">
          <div v-if="runs.length === 0 && !loading" class="empty-block"><n-empty description="还没有回测任务" /></div>
          <div
            v-for="item in runs"
            :key="item.run_id"
            class="run-item"
            :class="{ active: item.run_id === selectedRunId }"
            @click="selectRun(item.run_id)"
          >
            <div class="run-head">
              <span class="run-head-left">
                <n-checkbox
                  :checked="compareIds.includes(item.run_id)"
                  size="small"
                  @click.stop
                  @update:checked="(checked: boolean) => toggleCompare(item.run_id, checked)"
                />
                <span class="run-id num">{{ item.run_id }}</span>
              </span>
              <n-tag size="small" :bordered="false" :type="statusType(item.status)">{{ backtestStatusLabel(item.status) }}</n-tag>
            </div>
            <div class="run-meta num">{{ (item.universe || []).join(", ") }} · {{ item.progress }}%</div>
            <div class="run-meta">{{ fmtTime(item.created_at) }}</div>
          </div>
        </n-spin>
      </n-card>

      <n-card class="detail-card">
        <div v-if="!run" class="empty-block"><n-empty description="选择左侧任务查看报告" /></div>
        <n-spin v-else :show="detailLoading">
          <div class="detail-head">
            <div>
              <div class="detail-title num">{{ run.run_id }}</div>
              <div class="strategy-meta">{{ selectedMeta.strategyName }} · {{ (run.universe || []).join(", ") }}</div>
            </div>
            <n-space>
              <n-tag v-if="run.status === 'RUNNING' || run.status === 'PENDING'" size="small" :bordered="false" type="warning">{{ run.progress }}%</n-tag>
              <n-button v-if="report" size="small" @click="exportReport">导出 JSON</n-button>
              <n-button v-if="trades.length" size="small" @click="exportTradesCsv">导出 CSV</n-button>
              <n-button v-if="isBuiltinRun && report" size="small" @click="openScan">参数扫描</n-button>
              <n-button v-if="run.status === 'RUNNING' || run.status === 'PENDING'" size="small" type="error" @click="cancelRun">取消</n-button>
            </n-space>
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

          <div v-if="report" class="metrics">
            <div class="metric"><div class="metric-label">总收益</div><div class="metric-value num" :class="metricClass(report.metrics.total_return_pct)">{{ fmtNum(report.metrics.total_return_pct) }}%</div></div>
            <div class="metric"><div class="metric-label">最大回撤</div><div class="metric-value num text-down">{{ fmtNum(report.metrics.max_drawdown_pct) }}%</div></div>
            <div class="metric"><div class="metric-label">夏普</div><div class="metric-value num">{{ fmtNum(report.metrics.sharpe, 3) }}</div></div>
            <div class="metric"><div class="metric-label">胜率</div><div class="metric-value num">{{ fmtNum(report.metrics.win_rate_pct) }}%</div></div>
            <div class="metric"><div class="metric-label">交易</div><div class="metric-value num">{{ fmtNum(report.metrics.trade_count, 0) }}</div></div>
            <div class="metric"><div class="metric-label">换月</div><div class="metric-value num">{{ selectedMeta.rollCount }}</div></div>
          </div>

          <div class="chart-block">
            <div class="chart-head">
              <span class="section-label">权益曲线</span>
              <span class="chart-note">执行周期 {{ selectedMeta.executionInterval }} · 信号周期 {{ selectedMeta.signalIntervals.join(" / ") || "-" }} · 换月 {{ selectedMeta.rollAdjust }}</span>
            </div>
            <div ref="equityDom" class="equity-dom" />
          </div>

          <div class="chart-block">
            <div class="chart-head">
              <span class="section-label">K 线 / 买卖点</span>
              <n-space>
                <n-select v-model:value="chartSymbol" :options="symbols.map((s) => ({ label: s, value: s }))" size="tiny" style="width: 100px" @update:value="loadChart" />
                <n-select v-model:value="chartInterval" :options="chartIntervalOptions" size="tiny" style="width: 82px" @update:value="loadChart" />
              </n-space>
            </div>
            <KLineChart
              :bars="bars"
              :symbol="chartSymbol || symbols[0]"
              :interval="chartInterval"
              :markers="markers"
              :focus-ts="focusTs"
            />
          </div>

          <template v-if="rollEvents.length">
            <div class="section-head">
              <span class="section-label">换月事件</span>
              <span class="chart-note num">{{ rollEvents.length }} 次</span>
            </div>
            <div class="roll-table">
              <div class="roll-row roll-head-row">
                <span>时间</span><span>品种</span><span>旧合约 → 新合约</span><span>旧价</span><span>新价</span><span>来源</span>
              </div>
              <div v-for="(event, index) in rollEvents" :key="`${event.symbol}-${event.ts}-${index}`" class="roll-row">
                <span class="num">{{ fmtTime(event.ts) }}</span>
                <span class="num">{{ event.symbol }}</span>
                <span class="num">{{ event.old_contract }} → {{ event.new_contract }}</span>
                <span class="num">{{ fmtNum(event.old_price, 2) }}</span>
                <span class="num">{{ fmtNum(event.new_price, 2) }}</span>
                <n-tag size="tiny" :bordered="false" :type="rollSourceType(event)">{{ rollSourceLabel(event) }}</n-tag>
              </div>
            </div>
          </template>

          <div class="section-head">
            <span class="section-label">交易明细</span>
            <span class="chart-note num">{{ trades.length }} 笔</span>
          </div>
          <div class="trade-table">
            <div class="trade-row trade-head-row">
              <span>时间</span><span>品种/合约</span><span>方向</span><span>开平</span><span>手数</span><span>价格</span><span>手续费</span><span>盈亏</span>
            </div>
            <div v-for="(trade, index) in trades" :key="`${trade.ts}-${index}`" class="trade-row">
              <span class="num">{{ fmtTime(trade.ts) }}</span>
              <span class="num">{{ trade.symbol }} / {{ trade.contract }}</span>
              <span>{{ sideLabel(trade.direction) }}</span>
              <span>{{ offsetLabel(trade.offset) }}</span>
              <span class="num">{{ fmtNum(trade.quantity, 0) }}</span>
              <span class="num">{{ fmtNum(trade.price, 2) }}</span>
              <span class="num">{{ fmtNum(trade.commission) }}</span>
              <span class="num" :class="metricClass(trade.pnl ?? undefined)">{{ fmtNum(trade.pnl) }}</span>
            </div>
          </div>
        </n-spin>
      </n-card>
    </div>

    <n-modal v-model:show="createOpen" preset="card" title="新建回测" class="modal-card">
      <n-form label-placement="top" size="small">
        <n-form-item label="策略">
          <n-select :value="createForm.strategyId" :options="strategyOptions" @update:value="onStrategyChange" />
        </n-form-item>
        <n-form-item v-if="createForm.strategyId" label="策略版本">
          <n-select v-model:value="createForm.version" :options="versionOptions" />
        </n-form-item>
        <n-form-item label="品种（逗号分隔）">
          <n-input v-model:value="createForm.symbols" placeholder="rb, hc, i" />
        </n-form-item>
        <n-form-item v-if="createForm.strategyId" label="信号周期（逗号分隔）">
          <n-input v-model:value="createForm.signalIntervals" placeholder="15m, 60m" />
        </n-form-item>
        <n-form-item v-if="createForm.strategyId" label="执行周期">
          <n-select v-model:value="createForm.executionInterval" :options="[{ label: '1m', value: '1m' }, { label: '3m', value: '3m' }, { label: '5m', value: '5m' }]" />
        </n-form-item>
        <n-form-item v-else label="周期">
          <n-select v-model:value="createForm.interval" :options="[{ label: '日线', value: 'day' }, { label: '15m', value: '15m' }, { label: '1m', value: '1m' }]" />
        </n-form-item>
        <n-form-item label="初始资金">
          <n-input v-model:value="createForm.capital" />
        </n-form-item>
        <n-form-item label="单笔风险比例 / 止损倍数">
          <n-space>
            <n-input v-model:value="createForm.riskPct" style="width: 120px" />
            <n-input v-model:value="createForm.stopMultiplier" style="width: 120px" />
          </n-space>
        </n-form-item>
        <n-form-item label="参数（JSON，可选）">
          <n-input v-model:value="createForm.params" type="textarea" :autosize="{ minRows: 3, maxRows: 8 }" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="createOpen = false">取消</n-button>
          <n-button size="small" type="primary" @click="submitCreate">提交回测</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="compareOpen" preset="card" title="回测对比" class="compare-modal">
      <n-spin :show="compareLoading">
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
              {{ row.run.strategy_id }} / v{{ row.run.param_version }}
            </span>
          </div>
        </div>
      </n-spin>
    </n-modal>

    <n-modal v-model:show="scanOpen" preset="card" title="参数扫描（内置策略）" class="modal-card">
      <n-form label-placement="top" size="small">
        <n-form-item label="品种（逗号分隔）">
          <n-input v-model:value="scanForm.symbols" />
        </n-form-item>
        <n-form-item label="周期">
          <n-select
            v-model:value="scanForm.interval"
            :options="[{ label: '日线', value: 'day' }, { label: '15m', value: '15m' }, { label: '1m', value: '1m' }]"
          />
        </n-form-item>
        <n-form-item label="基础参数（JSON）">
          <n-input v-model:value="scanForm.params" type="textarea" :autosize="{ minRows: 3, maxRows: 7 }" />
        </n-form-item>
        <n-form-item label="扫描网格（JSON，最多 2 个参数）">
          <n-input v-model:value="scanForm.grid" type="textarea" :autosize="{ minRows: 3, maxRows: 7 }" />
        </n-form-item>
        <n-form-item label="初始资金 / 风险 / 止损">
          <n-space>
            <n-input v-model:value="scanForm.capital" style="width: 130px" />
            <n-input v-model:value="scanForm.riskPct" style="width: 100px" />
            <n-input v-model:value="scanForm.stopMultiplier" style="width: 100px" />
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
          <n-button size="small" @click="scanOpen = false">关闭</n-button>
          <n-button size="small" type="primary" :loading="scanLoading" @click="submitScan">开始扫描</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.backtest { padding: 4px 0 24px; }
.page-head { display: flex; align-items: flex-end; justify-content: space-between; margin-bottom: 12px; }
.page-title { font-size: 18px; font-weight: 600; }
.page-sub { margin-top: 4px; font-size: 12px; color: var(--text-tertiary); }
.page-alert { margin-bottom: 10px; }
.alert-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.layout { display: grid; grid-template-columns: 300px minmax(0, 1fr); gap: 12px; }
.list-card, .detail-card { min-height: 560px; }
.run-item { padding: 9px 10px; border-radius: 8px; cursor: pointer; border: 1px solid transparent; margin-bottom: 4px; }
.run-item:hover { background: var(--bg-hover); }
.run-item.active { background: var(--accent-soft); border-color: var(--accent); }
.run-head { display: flex; justify-content: space-between; gap: 8px; }
.run-id { font-size: 12px; font-weight: 600; }
.run-meta { margin-top: 3px; font-size: 11px; color: var(--text-tertiary); }
.detail-head { display: flex; align-items: flex-start; justify-content: space-between; margin-bottom: 8px; }
.detail-title { font-size: 15px; font-weight: 600; }
.strategy-meta { margin-top: 4px; font-size: 12px; color: var(--text-tertiary); }
.metrics { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; margin: 12px 0; }
.metric { padding: 9px 10px; border: 1px solid var(--border); border-radius: 8px; min-width: 0; }
.metric-label { font-size: 11px; color: var(--text-tertiary); }
.metric-value { margin-top: 4px; font-size: 17px; font-weight: 600; }
.chart-block { margin-top: 14px; }
.chart-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; }
.section-label { font-size: 12px; color: var(--text-secondary); }
.chart-note { font-size: 11px; color: var(--text-tertiary); }
.equity-dom { width: 100%; height: 220px; }
.section-head { display: flex; align-items: center; justify-content: space-between; margin: 16px 0 8px; }
.trade-table { border-top: 1px solid var(--border); }
.roll-table { border-top: 1px solid var(--border); }
.roll-row { display: grid; grid-template-columns: 1.1fr .6fr 1.6fr .8fr .8fr 1.1fr; gap: 8px; padding: 7px 4px; border-bottom: 1px solid var(--border); font-size: 12px; align-items: center; min-width: 700px; }
.roll-head-row { color: var(--text-tertiary); font-size: 11px; }
.trade-row { display: grid; grid-template-columns: 1.2fr 1.3fr .6fr .6fr .6fr .9fr .9fr .9fr; gap: 8px; padding: 7px 4px; border-bottom: 1px solid var(--border); font-size: 12px; }
.trade-head-row { color: var(--text-tertiary); font-size: 11px; }
.empty-block { padding: 40px 0; }
.modal-card { width: 620px; max-width: 94vw; }
.num { font-variant-numeric: tabular-nums; }
@media (max-width: 1100px) { .metrics { grid-template-columns: repeat(3, 1fr); } }
@media (max-width: 900px) { .layout { grid-template-columns: 1fr; } }
.run-head-left { display: flex; align-items: center; gap: 6px; min-width: 0; }
.trade-table { overflow-x: auto; }
.trade-row { min-width: 760px; }
.compare-modal { width: 860px; max-width: 96vw; }
.compare-table, .scan-table { overflow-x: auto; }
.compare-row, .scan-row { display: grid; gap: 8px; padding: 8px 4px; border-bottom: 1px solid var(--border); font-size: 12px; align-items: center; min-width: 620px; }
.compare-head, .scan-head { color: var(--text-tertiary); font-size: 11px; }
.scan-row { grid-template-columns: minmax(220px, 1.6fr) repeat(4, 1fr); }
.scan-hint { padding: 18px 0; color: var(--text-tertiary); font-size: 12px; }
</style>
