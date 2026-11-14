/** 结算工作台（S-10 / W12-C1）：手动文件导入 + 按日权益曲线 + 13 项指标。
 *
 *  关键约束：
 *  - 文件只在浏览器读取文本，再调 `import-auto`（不做 multipart，C20）；
 *  - 指标/曲线全部由后端 C21 计算：前端只展示 + hover 公式，缺失显示 `--`，
 *    数据不足显示空态/缺失提示，禁止插值或伪造；
 *  - 顶部 tabs：权益（日期范围 + 指标 + 曲线）、结算记录（列表 + 详情/对账）；
 *  - 无激活账号时不发结算/权益请求，显示空态（W3-07）；
 *  - R-17.3：本人在“当前账号 / 全部账号”间切换总视图；全部账号请求 aggregate=true
 *    且不带 account_id。普通用户的总视图只含本人现存账号（后端不返回 account_id=NULL
 *    的历史行，无 owner 快照不能安全归属）；只有 admin 全量才可能出现 account_name=null，
 *    此时按“已删除账号”展示。admin 查看他人 owner 时保持 owner_id 聚合现状，不渲染该切换；
 *  - 账号切换与日期范围请求使用序号丢弃旧响应；例行刷新静默。
 */
<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import * as echarts from "echarts";
import {
  NAlert,
  NButton,
  NCard,
  NCollapse,
  NCollapseItem,
  NDatePicker,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTabPane,
  NTabs,
  NTag,
  NTooltip,
  useMessage,
} from "naive-ui";
import {
  settlementsApi,
  type SettlementAutoResult,
  type SettlementEquityCurve,
  type SettlementFormat,
  type SettlementRecord,
} from "../api/settlements";
import { errorText } from "../lib/errors";
import { formatFileSize, readFileText } from "../lib/fileText";
import {
  SETTLEMENT_METRICS,
  formatSettlementMetric,
  settlementMetricClass,
  type SettlementMetricKey,
} from "../lib/settlementMetrics";
import { useAuthStore } from "../stores/auth";
import { useOwnerScopeStore } from "../stores/ownerScope";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { useThemeStore } from "../stores/theme";

const message = useMessage();
const auth = useAuthStore();
const accounts = useTradeAccountsStore();
const ownerScope = useOwnerScopeStore();
const theme = useThemeStore();
const isAdmin = computed(() => auth.user?.role === "admin");
/** P2-01：查看他人 owner 时只读，不允许导入；列表按 owner 聚合。 */
const viewingOther = computed(() => ownerScope.viewingOther);
const readOnly = computed(() => ownerScope.viewingOther);

const records = ref<SettlementRecord[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
const selected = ref<SettlementRecord | null>(null);
/** 顶部 tab：权益（默认）与结算记录；导入成功后自动切到记录页看结果。 */
const activeTab = ref<"equity" | "records">("equity");
/** R-17.3：本人记录视图口径（当前账号 / 全部账号）；owner 只读视图忽略此值。 */
const listScope = ref<"account" | "all">("account");
const listScopeOptions = [
  { label: "当前账号", value: "account" },
  { label: "全部账号", value: "all" },
];

const equityCurve = ref<SettlementEquityCurve | null>(null);
const equityLoading = ref(false);
const equityError = ref<string | null>(null);
const rangePreset = ref("all");
const customRange = ref<[number, number] | null>(null);
const equityDom = ref<HTMLDivElement | null>(null);
let equityChart: echarts.ECharts | null = null;
let _equitySeq = 0;
let _listSeq = 0;

const importOpen = ref(false);
const importing = ref(false);
const importError = ref<string | null>(null);
const importResult = ref<SettlementAutoResult | null>(null);
const importFileName = ref("");
const importFileSize = ref(0);
const importText = ref("");
const dragActive = ref(false);
const fileInput = ref<HTMLInputElement | null>(null);
const form = reactive({
  source: "simnow",
  date: "",
});

const activeId = computed(() => accounts.activeId);
const activeAccount = computed(() => accounts.active);
const noActiveAccount = computed(
  () => !viewingOther.value && accounts.loaded && accounts.activeId === null,
);
/** 全部账号视图不依赖激活账号；只有单账号视图才因无激活账号进入空态。 */
const aggregateView = computed(() => listScope.value === "all" && !viewingOther.value);
const showAccountName = computed(() => aggregateView.value);
const noAccountEmpty = computed(() => noActiveAccount.value && !aggregateView.value);
/** 权益曲线必须落到单账号：本人用激活账号，查看他人用 owner 的落点账号。 */
const equityNoAccount = computed(() => {
  if (viewingOther.value) {
    return ownerScope.scopedAccountId === null && !ownerScope.loadingAccounts;
  }
  return noActiveAccount.value;
});

const sourceOptions = [
  { label: "SimNow", value: "simnow" },
  { label: "券商", value: "broker" },
];

const rangeOptions = [
  { label: "近 1 月", value: "1m" },
  { label: "近 3 月", value: "3m" },
  { label: "近 1 年", value: "1y" },
  { label: "全部", value: "all" },
  { label: "自定义", value: "custom" },
];

function fmtTime(value: string): string {
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtDate(value: string): string {
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function isoDay(ts: number): string {
  const d = new Date(ts);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

const selectedDiff = computed(() => selected.value?.diff_summary.position_diffs ?? []);

/** W3-07：内部 source（ctp:<account_id>）映射为账号名；无映射显示友好标签。 */
function sourceLabel(source: string): string {
  const match = /^ctp:(\d+)$/.exec(source);
  if (!match) return source;
  const id = Number(match[1]);
  return accounts.accounts.find((item) => item.id === id)?.name ?? "CTP 柜台";
}

/** R-17.3：总视图行内的账号名称。
 *  只对实际返回的行兜底：account_name=null（admin 全量的历史/已删账号行）显示“已删除账号”；
 *  普通用户 aggregate 不返回 NULL 行，页面也不承诺展示这类行。 */
function accountLabel(row: SettlementRecord): string {
  return row.account_name ? row.account_name : "已删除账号";
}

function formatLabel(format: SettlementFormat): string {
  return format === "ctp" ? "CTP 标准文本" : "归一化 CSV";
}

/* ---------------- 列表 ---------------- */

async function refresh(options: { selectLatest?: boolean } = {}) {
  // 与权益曲线同款序号：账号切换/连续刷新时旧响应直接丢弃（W3-07/U4）。
  const seq = ++_listSeq;
  loading.value = true;
  error.value = null;
  if (!accounts.loaded) await accounts.load();
  if (seq !== _listSeq) return;
  if (accounts.error) {
    records.value = [];
    selected.value = null;
    equityCurve.value = null;
    error.value = `交易账号加载失败：${errorText(accounts.error)}`;
    loading.value = false;
    return;
  }
  const accountId = accounts.activeId;
  const ownerId = viewingOther.value ? ownerScope.ownerId : null;
  const aggregate = aggregateView.value;
  // W3-07：本人单账号视图无激活账号不发结算请求；全部账号视图不需要 activeId；
  // 查看他人时按 owner 聚合（只读）。
  if (ownerId === null && accountId === null && !aggregate) {
    records.value = [];
    selected.value = null;
    equityCurve.value = null;
    loading.value = false;
    return;
  }
  try {
    const resp = await settlementsApi.list(
      ownerId !== null
        ? { ownerId }
        : aggregate
          ? { aggregate: true }
          : { accountId: accountId as number },
    );
    if (seq !== _listSeq) return;
    records.value = resp.settlements;
    if (options.selectLatest) {
      selected.value = records.value[0] ?? null;
    } else if (!selected.value && records.value.length) {
      selected.value = records.value[0];
    } else if (selected.value) {
      selected.value = records.value.find((row) => row.id === selected.value?.id) ?? records.value[0] ?? null;
    }
  } catch (e) {
    if (seq !== _listSeq) return;
    // 失败清空旧数据并展示错误 + 重试（W3-03）
    records.value = [];
    selected.value = null;
    error.value = errorText(e, "结算记录加载失败");
  } finally {
    if (seq === _listSeq) loading.value = false;
  }
  // 旧请求不能触发新一轮权益请求，否则会把新账号的曲线覆盖成旧账号。
  if (seq !== _listSeq) return;
  await loadEquityCurve();
}

function onAccountChanged() {
  // 立即作废列表与权益的在途请求，再按新账号刷新。
  _listSeq += 1;
  _equitySeq += 1;
  records.value = [];
  selected.value = null;
  equityCurve.value = null;
  error.value = null;
  equityError.value = null;
  void refresh();
}

/** R-17.3：切换本人记录口径；旧请求序号作废，避免旧响应覆盖新视图。 */
function onListScopeChange(next: string | number | null) {
  const value: "account" | "all" = next === "all" ? "all" : "account";
  if (value === listScope.value) return;
  listScope.value = value;
  _listSeq += 1;
  records.value = [];
  selected.value = null;
  error.value = null;
  void refresh();
}

/* ---------------- 权益曲线 / 指标 ---------------- */

function rangeParams(): { start?: string; end?: string } {
  if (rangePreset.value === "all") return {};
  if (rangePreset.value === "custom") {
    if (!customRange.value) return {};
    return { start: isoDay(customRange.value[0]), end: isoDay(customRange.value[1]) };
  }
  const now = new Date();
  const end = isoDay(now.getTime());
  const startDate = new Date(now);
  if (rangePreset.value === "1m") startDate.setMonth(startDate.getMonth() - 1);
  else if (rangePreset.value === "3m") startDate.setMonth(startDate.getMonth() - 3);
  else if (rangePreset.value === "1y") startDate.setFullYear(startDate.getFullYear() - 1);
  return { start: isoDay(startDate.getTime()), end };
}

async function loadEquityCurve() {
  // 权益曲线仍要求单账号：他人 owner 取 active（否则首个）账号，无账号则空态。
  const accountId = viewingOther.value ? ownerScope.scopedAccountId : accounts.activeId;
  const seq = ++_equitySeq;
  if (accountId === null) {
    equityCurve.value = null;
    equityLoading.value = false;
    return;
  }
  equityLoading.value = true;
  equityError.value = null;
  const range = rangeParams();
  try {
    const resp = await settlementsApi.equityCurve(accountId, range.start, range.end);
    if (seq !== _equitySeq) return;
    equityCurve.value = resp;
    await nextTick();
    drawEquity();
  } catch (e) {
    if (seq !== _equitySeq) return;
    equityCurve.value = null;
    equityError.value = errorText(e, "权益曲线加载失败");
  } finally {
    if (seq === _equitySeq) equityLoading.value = false;
  }
}

function onRangeChange() {
  void loadEquityCurve();
}

function onCustomRangeChange(value: number | [number, number] | null) {
  customRange.value = Array.isArray(value) ? value : null;
  void loadEquityCurve();
}

const metricValue = (key: SettlementMetricKey): string | number | null =>
  equityCurve.value?.metrics[key] ?? null;

function metricLabel(key: SettlementMetricKey): string {
  return SETTLEMENT_METRICS.find((item) => item.key === key)?.label ?? key;
}

function metricFormula(key: SettlementMetricKey): string {
  return SETTLEMENT_METRICS.find((item) => item.key === key)?.formula ?? "";
}

function metricText(key: SettlementMetricKey): string {
  return formatSettlementMetric(key, metricValue(key));
}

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
  const points = equityCurve.value?.points ?? [];
  if (!equityDom.value || points.length === 0) return;
  if (!equityChart || equityChart.getDom() !== equityDom.value) {
    equityChart?.dispose();
    equityChart = echarts.init(equityDom.value);
  }
  const colors = _equityColors();
  equityChart.setOption(
    {
      backgroundColor: "transparent",
      grid: { left: 68, right: 18, top: 20, bottom: 30 },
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
        type: "category",
        data: points.map((p) => p.date),
        axisLabel: {
          color: colors.axis,
          fontSize: 10,
          formatter: (value: string) => value.slice(5),
        },
        axisLine: { lineStyle: { color: colors.border } },
      },
      yAxis: {
        type: "value",
        scale: true,
        axisLabel: { color: colors.axis, fontSize: 10 },
        splitLine: { lineStyle: { color: colors.border, type: "dashed" } },
      },
      series: [
        {
          name: "权益",
          type: "line",
          showSymbol: false,
          data: points.map((p) => Number(p.equity)),
          lineStyle: { width: 1.5, color: colors.line },
          areaStyle: { color: colors.area },
        },
      ],
    },
    true,
  );
  equityChart.resize();
}

// 亮/暗主题切换：读取新 CSS 变量后整体重绘（V24）。
watch(() => theme.mode, async () => {
  await nextTick();
  drawEquity();
});

// tab 切换回来时图表容器刚从隐藏恢复，按新尺寸重绘，避免 0 宽/旧尺寸。
watch(activeTab, async (tab) => {
  if (tab !== "equity") return;
  await nextTick();
  drawEquity();
});

function resizeEquity() {
  equityChart?.resize();
}

/* ---------------- 导入 ---------------- */

function openImport() {
  if (readOnly.value) {
    error.value = "正在只读查看他人账号，不能导入结算单；请先返回我的账号";
    return;
  }
  if (activeId.value === null) {
    error.value = "未激活交易账号，无法导入结算单";
    return;
  }
  if (!isAdmin.value) {
    error.value = "仅管理员可导入结算单";
    return;
  }
  form.source = "simnow";
  form.date = "";
  importError.value = null;
  importResult.value = null;
  importFileName.value = "";
  importFileSize.value = 0;
  importText.value = "";
  dragActive.value = false;
  importOpen.value = true;
}

function pickFile() {
  fileInput.value?.click();
}

async function setFile(file: File) {
  importError.value = null;
  importResult.value = null;
  try {
    const text = await readFileText(file);
    importText.value = text;
    importFileName.value = file.name;
    importFileSize.value = file.size;
    if (!text.trim()) importError.value = "文件内容为空，请选择结算单文件";
  } catch (e) {
    importError.value = errorText(e, "读取文件失败，请重试");
  }
}

async function onFilePicked(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = "";
  if (file) await setFile(file);
}

async function onDrop(event: DragEvent) {
  dragActive.value = false;
  const file = event.dataTransfer?.files?.[0];
  if (file) await setFile(file);
}

function clearFile() {
  if (importing.value) return;
  importFileName.value = "";
  importFileSize.value = 0;
  importText.value = "";
  importResult.value = null;
  importError.value = null;
}

async function submitImport() {
  if (importing.value) return;
  const accountId = activeId.value;
  if (accountId === null) {
    importError.value = "未激活交易账号，无法导入结算单";
    return;
  }
  if (!importText.value.trim()) {
    importError.value = "请选择结算单文件";
    return;
  }
  if (form.date && !/^\d{4}-\d{2}-\d{2}$/.test(form.date.trim())) {
    importError.value = "日期格式应为 YYYY-MM-DD";
    return;
  }
  importing.value = true;
  importError.value = null;
  importResult.value = null;
  try {
    const result = await settlementsApi.importAuto({
      text: importText.value,
      account_id: accountId,
      source: form.source,
      date: form.date.trim() || null,
    });
    importResult.value = result;
    message.success(`已导入 ${result.imported} 组，识别格式：${formatLabel(result.format)}`);
    await refresh({ selectLatest: true });
    // 导入后用户要看的是新记录与对账结果，切到记录 tab（权益指标仍可在权益 tab 查看）。
    activeTab.value = "records";
  } catch (e) {
    importError.value = errorText(e, "结算单导入失败");
  } finally {
    importing.value = false;
  }
}

/* ---------------- 生命周期 ---------------- */

watch(
  () => ownerScope.ownerId,
  () => onAccountChanged(),
);
// owner 账号列表异步返回后，权益曲线（仍要求单账号）才能确定落点账号。
watch(
  () => ownerScope.scopedAccountId,
  (accountId) => {
    if (viewingOther.value && accountId !== null) void loadEquityCurve();
  },
);

onMounted(() => {
  void refresh();
  window.addEventListener("trade-account-changed", onAccountChanged);
  window.addEventListener("resize", resizeEquity);
});
onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
  window.removeEventListener("resize", resizeEquity);
  equityChart?.dispose();
  equityChart = null;
});
</script>

<template>
  <div class="settlements">
    <div class="page-head">
      <div>
        <div class="page-title">结算</div>
        <div class="page-sub">结算单文件导入 · 对账差异 · 按日权益曲线与 13 项指标 · 可汇总本人全部账号</div>
      </div>
      <n-space>
        <n-button size="small" :loading="loading" @click="refresh()">刷新</n-button>
        <n-button
          size="small"
          type="primary"
          data-testid="settlements-import"
          :disabled="activeId === null || !isAdmin || readOnly"
          :title="readOnly ? '只读查看他人账号，不能导入' : activeId === null ? '未激活交易账号' : isAdmin ? '导入到当前激活账号' : '仅管理员可导入结算单'"
          @click="openImport"
        >
          导入结算单
        </n-button>
      </n-space>
    </div>

    <n-alert
      v-if="readOnly"
      type="info"
      :bordered="false"
      class="page-alert"
      data-testid="settlements-owner-readonly"
    >
      正在查看 {{ ownerScope.ownerName ?? "他人账号" }}（只读）：结算记录按该用户全部账号汇总，不能导入。权益曲线使用该用户当前激活账号。
    </n-alert>

    <n-alert v-if="error" type="error" closable class="page-alert" data-testid="settlements-error" @close="error = null">
      <div class="alert-row">
        <span>{{ error }}</span>
        <n-button size="tiny" tertiary data-testid="settlements-retry" @click="refresh()">重试</n-button>
      </div>
    </n-alert>

    <!-- display-directive="show"：两个 tab 保留 DOM，切换不重置列表/图表，既有 testid 仍可查询。 -->
    <n-tabs
      v-model:value="activeTab"
      type="line"
      class="settle-tabs"
      data-testid="settlements-tabs"
    >
      <n-tab-pane name="equity" tab="权益" display-directive="show">
        <n-card class="equity-card">
          <div v-if="equityNoAccount" class="empty-block" data-testid="settlements-equity-no-account">
            <n-empty :description="viewingOther ? '该用户暂无交易账号' : '未激活交易账号，无法查看权益曲线'">
              <template #extra>
                <n-button
                  v-if="!viewingOther"
                  size="small"
                  type="primary"
                  tertiary
                  @click="$router.push('/accounts')"
                >
                  前往交易账号页
                </n-button>
              </template>
            </n-empty>
          </div>
          <template v-else>
            <n-alert v-if="equityError" type="error" :bordered="false" class="page-alert" data-testid="settlements-equity-error">
              <div class="alert-row">
                <span>{{ equityError }}</span>
                <n-button size="tiny" tertiary @click="loadEquityCurve">重试</n-button>
              </div>
            </n-alert>
            <n-alert
              v-if="equityCurve?.missing.insufficient_points"
              type="info"
              :bordered="false"
              class="page-alert"
              data-testid="settlements-insufficient"
            >
              有效权益点不足 2 天，收益/回撤/夏普等曲线类指标暂不可用。
            </n-alert>
            <n-alert
              v-if="(equityCurve?.missing.days_without_equity ?? 0) > 0"
              type="warning"
              :bordered="false"
              class="page-alert"
              data-testid="settlements-missing-days"
            >
              区间内有 {{ equityCurve?.missing.days_without_equity }} 天缺少结算权益（未插值，仅参与缺失统计）。
            </n-alert>

            <div class="range-bar">
              <span class="section-label">日期范围</span>
              <n-space :size="8" align="center">
                <n-select
                  v-model:value="rangePreset"
                  :options="rangeOptions"
                  size="small"
                  style="width: 112px"
                  data-testid="settlements-range"
                  @update:value="onRangeChange"
                />
                <n-date-picker
                  v-if="rangePreset === 'custom'"
                  :value="customRange"
                  type="daterange"
                  size="small"
                  clearable
                  style="width: 250px"
                  @update:value="onCustomRangeChange"
                />
              </n-space>
            </div>

            <n-spin :show="equityLoading">
              <div class="metrics" data-testid="settlements-metrics">
                <n-tooltip v-for="metric in SETTLEMENT_METRICS" :key="metric.key" placement="top" :delay="200">
                  <template #trigger>
                    <div class="metric" :data-testid="`settlement-metric-${metric.key}`">
                      <div class="metric-label">{{ metricLabel(metric.key) }}</div>
                      <div class="metric-value num" :class="settlementMetricClass(metric.key, metricValue(metric.key))">
                        {{ metricText(metric.key) }}
                      </div>
                    </div>
                  </template>
                  <div class="metric-formula">{{ metricFormula(metric.key) }}</div>
                </n-tooltip>
              </div>

              <div class="chart-head">
                <span class="section-label">按日权益曲线</span>
                <span class="chart-note">
                  仅使用结算单中的客户权益 · 缺失日不插值 · 指标由后端计算
                  <template v-if="equityCurve?.range.start && equityCurve?.range.end">
                    · 曲线范围 {{ equityCurve.range.start }} ~ {{ equityCurve.range.end }}
                  </template>
                </span>
              </div>
              <div v-if="(equityCurve?.points.length ?? 0) > 0" ref="equityDom" class="equity-dom" data-testid="settlements-equity-chart" />
              <n-empty
                v-else
                class="chart-empty"
                description="暂无按日权益数据（需要导入包含“客户权益”的结算单）"
                data-testid="settlements-equity-empty"
              />
            </n-spin>
          </template>
        </n-card>
      </n-tab-pane>

      <n-tab-pane name="records" tab="结算记录" display-directive="show">
        <div class="layout">
          <n-card class="list-card" title="结算记录">
            <template v-if="!viewingOther" #header-extra>
              <n-select
                :value="listScope"
                :options="listScopeOptions"
                size="tiny"
                style="width: 108px"
                data-testid="settlements-scope"
                @update:value="onListScopeChange"
              />
            </template>
            <n-spin :show="loading">
              <div v-if="noAccountEmpty" class="empty-block" data-testid="no-active-account">
                <n-empty :description="viewingOther ? '该用户暂无交易账号' : '未激活交易账号，无法查看结算记录'">
                  <template #extra>
                    <n-button size="small" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
                  </template>
                </n-empty>
              </div>
              <div v-else-if="records.length === 0 && !loading" class="empty-block">
                <n-empty
                  :description="
                    viewingOther
                      ? '该用户还没有结算记录'
                      : aggregateView
                        ? '全部账号还没有结算记录'
                        : '当前账号还没有结算记录'
                  "
                />
              </div>
              <div
                v-for="row in records"
                :key="row.id"
                class="record"
                :class="{ active: row.id === selected?.id }"
                data-testid="settlement-row"
                @click="selected = row"
              >
                <div class="record-head">
                  <span class="num">{{ fmtDate(row.date) }}</span>
                  <n-tag size="tiny" :bordered="false" :type="row.diff_summary.ok ? 'success' : 'error'">
                    {{ row.diff_summary.ok ? "通过" : "差异" }}
                  </n-tag>
                </div>
                <div class="record-meta">
                  <!-- 总视图显示后端 account_name；单账号/owner 视图保持 source 映射现状。 -->
                  <span v-if="showAccountName" data-testid="settlement-account">{{ accountLabel(row) }}</span>
                  <span v-else>{{ sourceLabel(row.source) }}</span>
                  · 持仓 {{ row.diff_summary.settlement_position_count ?? 0 }}
                </div>
                <div class="record-meta">导入 {{ fmtTime(row.imported_at) }}</div>
              </div>
            </n-spin>
          </n-card>

          <n-card class="detail-card">
            <n-empty
              v-if="!selected"
              :description="noAccountEmpty ? '未激活交易账号' : '选择一条结算记录查看详情'"
            />
            <template v-else>
              <div class="detail-head">
                <div>
                  <div class="detail-title">{{ fmtDate(selected.date) }} · {{ sourceLabel(selected.source) }}</div>
                  <div class="detail-meta">
                    <template v-if="showAccountName">账号 {{ accountLabel(selected) }} · </template>
                    导入时间 {{ fmtTime(selected.imported_at) }}
                  </div>
                </div>
                <n-tag :bordered="false" :type="selected.diff_summary.ok ? 'success' : 'error'">
                  {{ selected.diff_summary.ok ? "对账通过" : "存在差异" }}
                </n-tag>
              </div>

              <n-collapse class="detail-collapse">
                <n-collapse-item title="结算详情（对账差异 / 资金）" name="detail">
                  <div class="metrics sub-metrics">
                    <div class="metric"><div class="metric-label">结算权益</div><div class="metric-value small num">{{ selected.diff_summary.equity ?? "--" }}</div></div>
                    <div class="metric"><div class="metric-label">本地持仓</div><div class="metric-value small num">{{ selected.diff_summary.local_position_count ?? "--" }}</div></div>
                    <div class="metric"><div class="metric-label">结算持仓</div><div class="metric-value small num">{{ selected.diff_summary.settlement_position_count ?? "--" }}</div></div>
                    <div class="metric"><div class="metric-label">差异</div><div class="metric-value small num" :class="selectedDiff.length ? 'text-up' : 'text-flat'">{{ selectedDiff.length }}</div></div>
                  </div>

                  <div class="section-label">资金</div>
                  <div class="cash-list">
                    <span v-for="(value, key) in selected.diff_summary.cash ?? {}" :key="key" class="cash-item num">
                      {{ key }}: {{ value }}
                    </span>
                    <span v-if="!Object.keys(selected.diff_summary.cash ?? {}).length" class="muted">无资金字段</span>
                  </div>

                  <div class="section-label">持仓差异</div>
                  <div v-if="selectedDiff.length" class="diff-list">
                    <div v-for="(diff, index) in selectedDiff" :key="index" class="diff-item">{{ diff }}</div>
                  </div>
                  <n-empty v-else description="本地持仓与结算持仓一致" />
                </n-collapse-item>
              </n-collapse>
            </template>
          </n-card>
        </div>
      </n-tab-pane>
    </n-tabs>

    <n-modal
      v-model:show="importOpen"
      preset="card"
      title="导入结算单"
      style="width: 620px; max-width: 94vw"
      :content-style="{ maxHeight: 'calc(100vh - 220px)', overflowY: 'auto' }"
      data-testid="settlements-import-modal"
      :mask-closable="!importing"
      :close-on-esc="!importing"
      :closable="!importing"
    >
      <n-alert v-if="importError" type="error" :bordered="false" class="page-alert" data-testid="settlements-import-error">
        {{ importError }}
      </n-alert>

      <n-form label-placement="top" size="small">
        <n-form-item label="交易账号">
          <span class="account-fixed" data-testid="settlements-import-account">
            {{ activeAccount?.name ?? "未激活交易账号" }}
          </span>
        </n-form-item>

        <n-form-item label="结算单文件" required>
          <div class="file-field">
            <input
              ref="fileInput"
              type="file"
              accept=".txt,.csv,text/plain,text/csv"
              class="hidden-input"
              data-testid="settlements-import-file-input"
              @change="onFilePicked"
            />
            <div
              class="drop-zone"
              :class="{ active: dragActive }"
              data-testid="settlements-drop-zone"
              @click="pickFile"
              @dragover.prevent="dragActive = true"
              @dragleave.prevent="dragActive = false"
              @drop.prevent="onDrop"
            >
              <template v-if="importFileName">
                <div class="file-name">{{ importFileName }}</div>
                <div class="file-meta">
                  {{ formatFileSize(importFileSize) }} · 已读取 {{ importText.length }} 字符
                  <n-button size="tiny" tertiary :disabled="importing" @click.stop="clearFile">移除</n-button>
                </div>
              </template>
              <template v-else>
                <div class="drop-title">选择文件或拖拽到此处</div>
                <div class="drop-hint">支持 CTP 标准文本 / 归一化 CSV；格式由后端自动识别</div>
              </template>
            </div>
          </div>
        </n-form-item>

        <n-form-item label="来源">
          <n-select v-model:value="form.source" :options="sourceOptions" />
        </n-form-item>
        <n-form-item label="日期（CSV 未包含日期时使用）">
          <n-input v-model:value="form.date" placeholder="YYYY-MM-DD（可留空）" />
        </n-form-item>
      </n-form>

      <div v-if="importResult" class="import-result" data-testid="settlements-import-result">
        <div class="import-result-head">
          <span>识别格式：<strong>{{ formatLabel(importResult.format) }}</strong></span>
          <n-tag size="small" :bordered="false" type="success">导入 {{ importResult.imported }} 组</n-tag>
        </div>
        <div v-for="(item, index) in importResult.results" :key="index" class="import-row">
          <span class="num">{{ fmtDate(item.date) }}</span>
          <span>{{ sourceLabel(item.source) }}</span>
          <n-tag size="tiny" :bordered="false" :type="item.ok ? 'success' : 'error'">
            {{ item.ok ? "对账通过" : `差异 ${item.position_diffs.length}` }}
          </n-tag>
          <span class="num">权益 {{ item.equity ?? "--" }}</span>
        </div>
      </div>

      <template #footer>
        <n-space justify="end">
          <n-button size="small" :disabled="importing" @click="importOpen = false">
            {{ importResult ? "完成" : "取消" }}
          </n-button>
          <n-button
            v-if="!importResult"
            size="small"
            type="primary"
            :loading="importing"
            :disabled="!importText.trim()"
            data-testid="settlements-import-submit"
            @click="submitImport"
          >
            导入
          </n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.settlements { padding: 4px 0 24px; }
.page-head { display: flex; align-items: flex-end; justify-content: space-between; margin-bottom: 12px; }
.page-title { font-size: var(--page-title-size); font-weight: 600; }
.page-sub { margin-top: 4px; font-size: 12px; color: var(--text-tertiary); }
.page-alert { margin-bottom: 10px; }
.alert-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.account-fixed { font-size: 13px; color: var(--text-primary); }
.layout { display: grid; grid-template-columns: var(--col-rail) minmax(0, 1fr); gap: var(--page-gap); }
.list-card, .detail-card { min-height: 540px; }
.settle-tabs { margin-top: 2px; }
.settle-tabs :deep(.n-tabs-nav) { margin-bottom: 12px; }
.equity-card { min-height: 540px; }
.record { padding: 9px 10px; border-radius: 8px; cursor: pointer; border: 1px solid transparent; margin-bottom: 4px; }
.record:hover { background: var(--bg-hover); }
.record.active { background: var(--accent-soft); border-color: var(--accent); }
.record-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12px; font-weight: 600; }
.record-meta { margin-top: 3px; font-size: 11px; color: var(--text-tertiary); }
.detail-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 12px; }
.detail-title { font-size: 16px; font-weight: 600; }
.detail-meta { margin-top: 4px; font-size: 11px; color: var(--text-tertiary); }
.range-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 4px 0 8px; }
.metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin: 8px 0 14px; }
.metric { padding: 9px 10px; border: 1px solid var(--border); border-radius: 8px; min-width: 0; cursor: default; }
.metric:hover { border-color: var(--border-strong); background: var(--bg-hover); }
.metric-label { font-size: 11px; color: var(--text-tertiary); }
.metric-value { margin-top: 4px; font-size: 20px; font-weight: 600; white-space: nowrap; }
.metric-value.small { font-size: 16px; }
.metric-formula { max-width: 320px; white-space: pre-line; line-height: 1.5; font-size: 12px; }
.sub-metrics { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.chart-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.section-label { display: block; margin: 12px 0 8px; font-size: 12px; color: var(--text-secondary); }
.chart-note { font-size: 11px; color: var(--text-tertiary); }
.equity-dom { width: 100%; height: 260px; }
.chart-empty { padding: 28px 0; }
.detail-collapse { margin-top: 18px; }
.cash-list { display: flex; flex-wrap: wrap; gap: 8px; }
.cash-item { padding: 5px 8px; border: 1px solid var(--border); border-radius: 6px; font-size: 12px; }
.diff-list { border-top: 1px solid var(--border); }
.diff-item { padding: 8px 4px; border-bottom: 1px solid var(--border); color: var(--danger, #f0304a); font-size: 12px; }
.muted { color: var(--text-tertiary); font-size: 12px; }
.empty-block {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 360px;
  padding: 24px 0;
}
.num { font-variant-numeric: tabular-nums; }
.hidden-input { display: none; }
.file-field { width: 100%; }
.drop-zone { border: 1px dashed var(--border-strong); border-radius: 8px; padding: 18px 16px; text-align: center; cursor: pointer; transition: border-color var(--transition), background var(--transition); }
.drop-zone:hover, .drop-zone.active { border-color: var(--accent); background: var(--accent-soft); }
.drop-title { font-size: 13px; color: var(--text-primary); }
.drop-hint { margin-top: 4px; font-size: 11px; color: var(--text-tertiary); }
.file-name { font-size: 13px; color: var(--text-primary); word-break: break-all; }
.file-meta { margin-top: 4px; display: flex; align-items: center; justify-content: center; gap: 8px; font-size: 11px; color: var(--text-tertiary); }
.import-result { margin-top: 8px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-surface-2); }
.import-result-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; font-size: 12px; margin-bottom: 8px; }
.import-row { display: grid; grid-template-columns: 100px 1fr auto 140px; gap: 8px; align-items: center; padding: 5px 0; border-top: 1px solid var(--border); font-size: 12px; }
@media (max-width: 1100px) { .metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
@media (max-width: 900px) {
  .layout { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 760px) {
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .page-head { align-items: flex-start; flex-direction: column; gap: 8px; }
}
</style>
