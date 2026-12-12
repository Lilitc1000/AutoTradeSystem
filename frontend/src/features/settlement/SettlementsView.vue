<script setup lang="ts">
/** 结算工作台：手动文件导入 + 按日权益曲线 + 13 项指标。
 *
 *  关键约束：
 *  - 文件只在浏览器读取文本，再调 `import-auto`（不做 multipart，C20）；
 *  - 指标/曲线全部由后端 C21 计算：前端只展示 + hover 公式，缺失显示 `--`，
 *    数据不足显示空态/缺失提示，禁止插值或伪造；
 *  - 顶部 tabs：权益（日期范围 + 指标 + 曲线）、结算记录（列表 + 详情/对账）；
 *  - 无激活账号时不发结算/权益请求，显示空态；
 *  - R-17.3：本人在“当前激活账号 / 全部账号 / 本人具体账号”间切换；全部账号请求
 *    aggregate=true 且不带 account_id。普通用户与 admin 的总视图都只含现存账号
 *    （后端不返回 account_id=NULL 的历史行，无 owner 快照不能安全归属）。admin 查看
 *    他人 owner 时保持 owner_id 聚合现状，不渲染该切换；
 *  - 结算记录另有独立的日期范围与后端分页（page/limit）；筛选/翻页变化回到第 1 页，
 *    切换时清空旧列表避免“新筛选 + 旧数据”错乱。权益 Tab 的日期范围与记录筛选完全分离；
 *  - 账号切换与列表/权益请求使用序号丢弃旧响应；例行刷新静默。
 *  - 选中行按 id 拉详情板块；快速切换时用序号丢弃旧响应；
 *    详情永不展示原文，也不提供原文入口（INV-S2-16）。旧行/JSON/快照按
 *    sections_status 显式降级；旧后端无详情端点（404）时只保留列表摘要。
 *    导出仅 CSV（fetch→blob），无 exportable 时禁用，不伪造空文件。
 *
 *  展示层拆分：权益 Tab / 记录列表 / 详情面板 / 导入弹窗分别在 `components/`。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NSpace,
  NTabPane,
  NTabs,
  useMessage,
  type SelectOption,
} from "naive-ui";
import {
  settlementsApi,
  settlementCsvFilename,
  type SettlementAutoResult,
  type SettlementDetail,
  type SettlementEquityCurve,
  type SettlementListQuery,
  type SettlementRecord,
} from "../../api/settlements";
import { errorText, parseError } from "../../lib/errors";
import { formatLabel, isoDay } from "./lib/settlementDisplay";
import { useAuthStore } from "../../stores/auth";
import { useOwnerScopeStore } from "../../stores/ownerScope";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import SettlementDetailPanel from "./components/SettlementDetailPanel.vue";
import SettlementEquityTab from "./components/SettlementEquityTab.vue";
import SettlementImportModal from "./components/SettlementImportModal.vue";
import SettlementRecordList from "./components/SettlementRecordList.vue";
import type { SettlementImportPayload } from "./lib/settlementImport";

const message = useMessage();
const auth = useAuthStore();
const accounts = useTradeAccountsStore();
const ownerScope = useOwnerScopeStore();
const isAdmin = computed(() => auth.user?.role === "admin");
/** 查看他人 owner 时只读，不允许导入；列表按 owner 聚合。 */
const viewingOther = computed(() => ownerScope.viewingOther);
const readOnly = computed(() => ownerScope.viewingOther);

const records = ref<SettlementRecord[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
const selected = ref<SettlementRecord | null>(null);
/** 顶部 tab：权益（默认）与结算记录；导入成功后自动切到记录页看结果。 */
const activeTab = ref<"equity" | "records">("equity");
/** 记录筛选：默认跟随当前激活账号；all=本人总视图；number=本人具体账号 id。 */
type ListScope = "active" | "all" | number;
const listScope = ref<ListScope>("active");
/** 结算记录自己的日期范围（毫秒时间戳），与权益 Tab 的 rangePreset/customRange 无关。 */
const recordRange = ref<[number, number] | null>(null);
const page = ref(1);
const pageSize = ref(20);
const total = ref(0);
const pageSizeOptions = [
  { label: "20 条/页", value: 20 },
  { label: "50 条/页", value: 50 },
  { label: "100 条/页", value: 100 },
];

const equityCurve = ref<SettlementEquityCurve | null>(null);
const equityLoading = ref(false);
const equityError = ref<string | null>(null);
const rangePreset = ref("all");
const customRange = ref<[number, number] | null>(null);
let _equitySeq = 0;
let _listSeq = 0;

const importOpen = ref(false);
const importing = ref(false);
const importError = ref<string | null>(null);
const importResult = ref<SettlementAutoResult | null>(null);
const importKey = ref(0);

const activeId = computed(() => accounts.activeId);
const activeAccount = computed(() => accounts.active);
const noActiveAccount = computed(
  () => !viewingOther.value && accounts.loaded && accounts.activeId === null,
);
/** 全部账号视图不依赖激活账号；只有单账号视图才因无激活账号进入空态。 */
const aggregateView = computed(() => listScope.value === "all" && !viewingOther.value);
const showAccountName = computed(() => aggregateView.value);
/** 当前筛选落到的单账号 id；全部账号/owner 视图为 null。 */
const selectedAccountId = computed<number | null>(() => {
  if (viewingOther.value || listScope.value === "all") return null;
  if (listScope.value === "active") return accounts.activeId;
  return listScope.value;
});
/** 只有“当前激活账号”视图在无激活账号时进入空态；显式选中具体账号仍可查询。 */
const noAccountEmpty = computed(
  () => !viewingOther.value && listScope.value === "active" && noActiveAccount.value,
);
/** 本人账号（admin 的 accounts 列表可能混入他人账号，筛选必须按 owner_id 收窄）。 */
const myAccounts = computed(() => {
  const myId = accounts.myId;
  if (myId === null) return [];
  return accounts.accounts.filter((item) => item.owner_id === myId);
});
/** 记录筛选下拉：当前激活账号 / 全部账号 / 本人具体账号（排除已单列的激活账号）。 */
const accountOptions = computed<SelectOption[]>(() => {
  const active = activeAccount.value;
  const options: SelectOption[] = [
    {
      label: active ? `当前激活账号（${active.name}）` : "当前激活账号（未激活）",
      value: "active",
    },
    { label: "全部账号", value: "all" },
  ];
  const mine = myAccounts.value.filter((item) => item.id !== active?.id);
  if (mine.length) {
    options.push({
      type: "group",
      key: "mine",
      label: "本人账号",
      children: mine.map((item) => ({ label: item.name, value: item.id })),
    });
  }
  return options;
});
/** 权益曲线必须落到单账号：本人用激活账号，查看他人用 owner 的落点账号。 */
const equityNoAccount = computed(() => {
  if (viewingOther.value) {
    return ownerScope.scopedAccountId === null && !ownerScope.loadingAccounts;
  }
  return noActiveAccount.value;
});

/* ---------------- 详情与导出 ---------------- */

const detail = ref<SettlementDetail | null>(null);
const detailLoading = ref(false);
const detailError = ref<string | null>(null);
/** 旧后端无详情端点 / 响应缺 sections_status：只保留列表摘要，不伪造板块。 */
const detailLegacy = ref(false);
const exporting = ref(false);
const exportError = ref<string | null>(null);
let _detailSeq = 0;

const exportable = computed(() => detail.value?.exportable === true);
/** 详情成功才显示导出入口；旧后端/404 时隐藏（不提供原文或空文件入口）。 */
const exportVisible = computed(() => detail.value !== null);

function _resetDetail(): void {
  _detailSeq += 1;
  detail.value = null;
  detailLoading.value = false;
  detailError.value = null;
  detailLegacy.value = false;
  exportError.value = null;
}

/** 拉取选中行详情；快速切换靠序号丢弃旧响应（与列表/权益同模板）。 */
async function loadDetail(): Promise<void> {
  const row = selected.value;
  if (!row) {
    _resetDetail();
    return;
  }
  const seq = ++_detailSeq;
  detail.value = null;
  detailLoading.value = true;
  detailError.value = null;
  detailLegacy.value = false;
  exportError.value = null;
  try {
    const resp = await settlementsApi.detail(row.id);
    if (seq !== _detailSeq) return;
    if (typeof resp.sections_status !== "string") {
      // 旧后端没有板块契约：按历史记录降级，不把空响应当解析失败。
      detailLegacy.value = true;
      return;
    }
    detail.value = resp;
  } catch (e) {
    if (seq !== _detailSeq) return;
    if (parseError(e).status === 404) {
      // 旧后端无详情端点；真实无权同样统一 404（不泄露存在性），按历史记录处理。
      detailLegacy.value = true;
      detailError.value = null;
    } else {
      detailError.value = errorText(e, "完整板块加载失败");
    }
  } finally {
    if (seq === _detailSeq) detailLoading.value = false;
  }
}

/** 触发浏览器下载；jsdom 测试会 mock createObjectURL。 */
function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}

async function exportDetailCsv(): Promise<void> {
  const row = selected.value;
  if (!row || exporting.value) return;
  if (!exportable.value) {
    message.warning("该结算单没有可导出的板块或持仓");
    return;
  }
  exporting.value = true;
  exportError.value = null;
  try {
    const { blob, filename } = await settlementsApi.exportCsv(row.id);
    downloadBlob(blob, filename ?? settlementCsvFilename(row.id, row.date));
    message.success("CSV 已开始下载");
  } catch (e) {
    exportError.value = errorText(e, "CSV 导出失败，请稍后重试");
  } finally {
    exporting.value = false;
  }
}

// 选中记录变化才请求详情；列表刷新后同 id 的新对象不重复拉取。
watch(
  () => selected.value?.id ?? null,
  () => {
    void loadDetail();
  },
);

function onSelect(row: SettlementRecord): void {
  selected.value = row;
}

/* ---------------- 列表 ---------------- */

/** 结算记录日期筛选（含起止，YYYY-MM-DD）；与权益 Tab 的范围状态完全独立。 */
function recordRangeParams(): { start?: string; end?: string } {
  if (!recordRange.value) return {};
  return { start: isoDay(recordRange.value[0]), end: isoDay(recordRange.value[1]) };
}

/** 作废在途列表请求并清空旧数据，避免“新筛选 + 旧列表”错乱。
 *  翻页时 total 不变，保留分页控件避免闪烁；切换筛选才清空。 */
function _invalidateList(clearTotal = true): void {
  _listSeq += 1;
  records.value = [];
  selected.value = null;
  if (clearTotal) total.value = 0;
  error.value = null;
}

/** 筛选（账号/日期/每页大小）变化统一回第 1 页再请求。 */
function _resetPageAndReload(): void {
  page.value = 1;
  _invalidateList();
  void refresh();
}

async function refresh(options: { selectLatest?: boolean } = {}) {
  // 与权益曲线同款序号：账号切换/连续刷新时旧响应直接丢弃。
  const seq = ++_listSeq;
  loading.value = true;
  error.value = null;
  if (!accounts.loaded) await accounts.load();
  if (seq !== _listSeq) return;
  if (accounts.error) {
    records.value = [];
    selected.value = null;
    equityCurve.value = null;
    total.value = 0;
    error.value = `交易账号加载失败：${errorText(accounts.error)}`;
    loading.value = false;
    return;
  }
  const accountId = selectedAccountId.value;
  const ownerId = viewingOther.value ? ownerScope.ownerId : null;
  const aggregate = aggregateView.value;
  // 本人“当前激活账号”视图无激活账号不发结算请求；全部账号视图不需要
  // activeId；查看他人时按 owner 聚合（只读）。显式选中具体账号不受此限制。
  if (ownerId === null && accountId === null && !aggregate) {
    records.value = [];
    selected.value = null;
    equityCurve.value = null;
    total.value = 0;
    loading.value = false;
    return;
  }
  const range = recordRangeParams();
  const query: SettlementListQuery = { page: page.value, limit: pageSize.value };
  if (ownerId !== null) query.ownerId = ownerId;
  else if (aggregate) query.aggregate = true;
  else if (accountId !== null) query.accountId = accountId;
  if (range.start) query.startDate = range.start;
  if (range.end) query.endDate = range.end;
  try {
    const resp = await settlementsApi.list(query);
    if (seq !== _listSeq) return;
    records.value = resp.settlements;
    // 旧后端/测试 mock 可能缺分页字段：按当前页条数兜底，不伪造更多页。
    total.value = typeof resp.total === "number" ? resp.total : resp.settlements.length;
    if (typeof resp.page === "number") page.value = resp.page;
    if (options.selectLatest) {
      selected.value = records.value[0] ?? null;
    } else if (!selected.value && records.value.length) {
      selected.value = records.value[0];
    } else if (selected.value) {
      selected.value = records.value.find((row) => row.id === selected.value?.id) ?? records.value[0] ?? null;
    }
  } catch (e) {
    if (seq !== _listSeq) return;
    // 失败清空旧数据并展示错误 + 重试。
    records.value = [];
    selected.value = null;
    total.value = 0;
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
  // 顶栏切换激活账号后回到“当前激活账号”视图并回到第 1 页（日期/每页大小保留）。
  listScope.value = "active";
  page.value = 1;
  total.value = 0;
  void refresh();
}

/** R-17.3：切换记录筛选；旧请求序号作废，避免旧响应覆盖新视图。 */
function onListScopeChange(next: string | number | null) {
  const value: ListScope =
    next === "all"
      ? "all"
      : next === "active" || next === null
        ? "active"
        : typeof next === "number"
          ? next
          : "active";
  if (value === listScope.value) return;
  listScope.value = value;
  _resetPageAndReload();
}

/** 结算记录日期范围：清空 = 不传 start_date/end_date。 */
function onRecordRangeChange(value: number | [number, number] | null) {
  const next = Array.isArray(value) ? value : null;
  const current = recordRange.value;
  if (
    (next === null && current === null) ||
    (next !== null && current !== null && next[0] === current[0] && next[1] === current[1])
  ) {
    return;
  }
  recordRange.value = next;
  _resetPageAndReload();
}

/** 页码切换：请求后端对应页；旧响应由序号丢弃。 */
function onPageChange(next: number) {
  if (next === page.value) return;
  page.value = next;
  _invalidateList(false);
  void refresh();
}

/** 每页大小变化回到第 1 页（后端已做稳定排序，前端不自行截断）。 */
function onPageSizeChange(next: number) {
  if (next === pageSize.value) return;
  pageSize.value = next;
  _resetPageAndReload();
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
  } catch (e) {
    if (seq !== _equitySeq) return;
    equityCurve.value = null;
    equityError.value = errorText(e, "权益曲线加载失败");
  } finally {
    if (seq === _equitySeq) equityLoading.value = false;
  }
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
  importError.value = null;
  importResult.value = null;
  importKey.value += 1;
  importOpen.value = true;
}

function onImportShowChange(value: boolean): void {
  importOpen.value = value;
}

function onImportResetResult(): void {
  importResult.value = null;
  importError.value = null;
}

/** 子组件校验通过后提交：API 调用留在页面。 */
async function submitImport(payload: SettlementImportPayload): Promise<void> {
  if (importing.value) return;
  importing.value = true;
  importError.value = null;
  importResult.value = null;
  try {
    const result = await settlementsApi.importAuto(payload);
    importResult.value = result;
    message.success(`已导入 ${result.imported} 组，识别格式：${formatLabel(result.format)}`);
    // 新记录按 date DESC 落在最前：回第 1 页再选中最新一条（日期筛选保留）。
    page.value = 1;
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
});
onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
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
        <SettlementEquityTab
          v-model:range-preset="rangePreset"
          v-model:custom-range="customRange"
          :active="activeTab === 'equity'"
          :curve="equityCurve"
          :loading="equityLoading"
          :error="equityError"
          :no-account="equityNoAccount"
          :viewing-other="viewingOther"
          @range-change="loadEquityCurve"
        />
      </n-tab-pane>

      <n-tab-pane name="records" tab="结算记录" display-directive="show">
        <div class="layout">
          <SettlementRecordList
            :records="records"
            :selected-id="selected?.id ?? null"
            :loading="loading"
            :no-account-empty="noAccountEmpty"
            :viewing-other="viewingOther"
            :aggregate-view="aggregateView"
            :show-account-name="showAccountName"
            :list-scope="listScope"
            :account-options="accountOptions"
            :record-range="recordRange"
            :page="page"
            :page-size="pageSize"
            :total="total"
            :page-size-options="pageSizeOptions"
            :accounts="accounts.accounts"
            @select="onSelect"
            @scope-change="onListScopeChange"
            @record-range-change="onRecordRangeChange"
            @page-change="onPageChange"
            @page-size-change="onPageSizeChange"
          />

          <SettlementDetailPanel
            :selected="selected"
            :detail="detail"
            :detail-loading="detailLoading"
            :detail-error="detailError"
            :detail-legacy="detailLegacy"
            :exporting="exporting"
            :export-error="exportError"
            :exportable="exportable"
            :export-visible="exportVisible"
            :no-account-empty="noAccountEmpty"
            :accounts="accounts.accounts"
            :show-account-name="showAccountName"
            @export="exportDetailCsv"
            @retry-detail="loadDetail"
          />
        </div>
      </n-tab-pane>
    </n-tabs>

    <SettlementImportModal
      :show="importOpen"
      :open-key="importKey"
      :account-id="activeId"
      :account-name="activeAccount?.name ?? ''"
      :importing="importing"
      :import-error="importError"
      :import-result="importResult"
      :accounts="accounts.accounts"
      @update:show="onImportShowChange"
      @submit="submitImport"
      @reset-result="onImportResetResult"
    />
  </div>
</template>

<style scoped>
.settlements {
  padding: 4px 0 24px;
}
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  margin-bottom: 12px;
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
.page-alert {
  margin-bottom: 10px;
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.layout {
  display: grid;
  grid-template-columns: var(--col-rail) minmax(0, 1fr);
  gap: var(--page-gap);
}
.settle-tabs {
  margin-top: 2px;
}
.settle-tabs :deep(.n-tabs-nav) {
  margin-bottom: 12px;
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
