/** 结算工作台（S-10 / W12-C1）：手动文件导入 + 按日权益曲线 + 13 项指标。
 *
 *  关键约束：
 *  - 文件只在浏览器读取文本，再调 `import-auto`（不做 multipart，C20）；
 *  - 指标/曲线全部由后端 C21 计算：前端只展示 + hover 公式，缺失显示 `--`，
 *    数据不足显示空态/缺失提示，禁止插值或伪造；
 *  - 顶部 tabs：权益（日期范围 + 指标 + 曲线）、结算记录（列表 + 详情/对账）；
 *  - 无激活账号时不发结算/权益请求，显示空态（W3-07）；
 *  - R-17.3：本人在“当前激活账号 / 全部账号 / 本人具体账号”间切换；全部账号请求
 *    aggregate=true 且不带 account_id。普通用户的总视图只含本人现存账号（后端不返回
 *    account_id=NULL 的历史行，无 owner 快照不能安全归属）；只有 admin 全量才可能出现
 *    account_name=null，此时按“已删除账号”展示。admin 查看他人 owner 时保持 owner_id
 *    聚合现状，不渲染该切换；
 *  - 结算记录另有独立的日期范围与后端分页（page/limit）；筛选/翻页变化回到第 1 页，
 *    切换时清空旧列表避免“新筛选 + 旧数据”错乱。权益 Tab 的日期范围与记录筛选完全分离；
 *  - 账号切换与列表/权益请求使用序号丢弃旧响应；例行刷新静默。
 *  - Wave S2-C：选中行按 id 拉详情板块（同样用序号丢弃快速切换的旧响应）；
 *    详情永不展示原文，也不提供原文入口（INV-S2-16）。旧行/JSON/快照按
 *    sections_status 显式降级；旧后端无详情端点（404）时只保留列表摘要。
 *    导出仅 CSV（fetch→blob），无 exportable 时禁用，不伪造空文件。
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
  NPagination,
  NSelect,
  NSpace,
  NSpin,
  NTabPane,
  NTabs,
  NTag,
  NTooltip,
  useMessage,
  type SelectOption,
} from "naive-ui";
import {
  settlementsApi,
  settlementCsvFilename,
  type SettlementAutoResult,
  type SettlementDetail,
  type SettlementEquityCurve,
  type SettlementFormat,
  type SettlementFundItem,
  type SettlementListQuery,
  type SettlementRecord,
  type SettlementSectionRow,
} from "../../api/settlements";
import { errorText, parseError } from "../../lib/errors";
import { formatFileSize, readFileText } from "../../lib/fileText";
import {
  SETTLEMENT_METRICS,
  formatSettlementMetric,
  settlementMetricClass,
  type SettlementMetricKey,
} from "../../lib/settlementMetrics";
import { useAuthStore } from "../../stores/auth";
import { useOwnerScopeStore } from "../../stores/ownerScope";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import { useThemeStore } from "../../stores/theme";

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

/* ---------------- 详情板块与导出（Wave S2-C） ---------------- */

type SectionKey =
  | "funds"
  | "cash_flows"
  | "trades"
  | "closes"
  | "positions"
  | "position_summary"
  | "delivery";

interface SectionColumn {
  key: string;
  label: string;
  numeric?: boolean;
}

interface VisibleSection {
  key: SectionKey;
  label: string;
  derived: boolean;
}

/** 固定板块顺序与中文名，与后端 CSV §7.3 一致；absent 不渲染。 */
const SECTION_KEYS: SectionKey[] = [
  "funds",
  "cash_flows",
  "trades",
  "closes",
  "positions",
  "position_summary",
  "delivery",
];
const SECTION_LABELS: Record<SectionKey, string> = {
  funds: "结算单资金状况",
  cash_flows: "出入金",
  trades: "成交明细",
  closes: "平仓明细",
  positions: "持仓明细",
  position_summary: "持仓汇总",
  delivery: "交割明细",
};
/** 表格列只放展示字段；金额/数量/价格列右对齐 + 等宽数字。 */
const SECTION_COLUMNS: Record<SectionKey, SectionColumn[]> = {
  funds: [],
  cash_flows: [
    { key: "date", label: "日期" },
    { key: "type", label: "类型" },
    { key: "amount", label: "金额", numeric: true },
  ],
  trades: [
    { key: "date", label: "日期" },
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "offset", label: "开平" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "price", label: "成交价", numeric: true },
    { key: "amount", label: "成交额", numeric: true },
    { key: "fee", label: "手续费", numeric: true },
    { key: "close_pnl", label: "平仓盈亏", numeric: true },
  ],
  closes: [
    { key: "date", label: "日期" },
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "open_price", label: "开仓价", numeric: true },
    { key: "price", label: "成交价", numeric: true },
    { key: "close_pnl", label: "平仓盈亏", numeric: true },
  ],
  positions: [
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "avg_price", label: "均价", numeric: true },
    { key: "settle_price", label: "结算价", numeric: true },
    { key: "margin", label: "保证金", numeric: true },
    { key: "position_pnl", label: "持仓盈亏", numeric: true },
  ],
  position_summary: [
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "avg_price", label: "均价", numeric: true },
    { key: "settle_price", label: "结算价", numeric: true },
    { key: "margin", label: "保证金", numeric: true },
    { key: "position_pnl", label: "持仓盈亏", numeric: true },
  ],
  delivery: [
    { key: "date", label: "日期" },
    { key: "contract", label: "合约" },
    { key: "direction", label: "方向" },
    { key: "quantity", label: "数量", numeric: true },
    { key: "price", label: "价格", numeric: true },
    { key: "amount", label: "金额", numeric: true },
  ],
};
/** 未解析原因 → 面向用户的中文（后端 reason 有限枚举，不展示原文）。 */
const SECTION_REASON_LABELS: Record<string, string> = {
  header_unrecognized: "表头未识别，无法解析该板块",
  row_invalid: "部分行数据非法，已跳过",
  text_truncated: "原文内容不完整，无法解析该板块",
  unknown_section: "存在无法识别的板块标题",
};
/** 对账资金摘要的 cash key 以后端规范英文键为准；只映射已知项，未知 key 原样展示（不猜字段）。 */
const CASH_KEY_LABELS: Record<string, string> = {
  margin: "保证金占用",
  // 与后端 `_FUND_LABELS.balance` 保持一致，避免同一字段两处不同译名。
  balance: "期末结存",
  available: "可用资金",
  commission: "手续费",
  equity: "客户权益",
};

function cashLabel(key: string): string {
  return CASH_KEY_LABELS[key.toLowerCase()] ?? key;
}

const DIRECTION_LABELS: Record<string, string> = { LONG: "多", SHORT: "空", UNKNOWN: "未知" };
const OFFSET_LABELS: Record<string, string> = {
  OPEN: "开仓",
  CLOSE: "平仓",
  CLOSE_TODAY: "平今",
  CLOSE_YESTERDAY: "平昨",
  UNKNOWN: "未知",
};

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

const visibleSections = computed<VisibleSection[]>(() => {
  const sections = detail.value?.sections;
  if (!sections) return [];
  const out: VisibleSection[] = [];
  for (const key of SECTION_KEYS) {
    const section = sections[key];
    // 只显示 parsed 且有内容；unparsed 走下方 warning，absent 不显示。
    if (!section || section.status !== "parsed") continue;
    if (!_sectionHasContent(key)) continue;
    const derived =
      key === "positions" &&
      "derived_from" in section &&
      section.derived_from === "settlement_positions";
    out.push({
      key,
      label: derived ? `${SECTION_LABELS[key]}（来自导入留档）` : SECTION_LABELS[key],
      derived,
    });
  }
  return out;
});

/** unparsed 板块 + 中文原因；不展示空表冒充解析成功。 */
const unparsedSections = computed<{ key: SectionKey; label: string; reason: string }[]>(() => {
  const sections = detail.value?.sections;
  if (!sections) return [];
  const out: { key: SectionKey; label: string; reason: string }[] = [];
  for (const key of SECTION_KEYS) {
    const section = sections[key];
    if (!section || section.status !== "unparsed") continue;
    out.push({
      key,
      label: SECTION_LABELS[key],
      reason: section.reason ? sectionReasonText(section.reason) : "原因未知",
    });
  }
  return out;
});

const sectionsDerived = computed(() => visibleSections.value.some((section) => section.derived));

function _sectionHasContent(key: SectionKey): boolean {
  const section = detail.value?.sections?.[key];
  if (!section) return false;
  if (key === "funds") {
    const items = "items" in section ? section.items : null;
    return Array.isArray(items) && items.length > 0;
  }
  const rows = "rows" in section ? section.rows : null;
  return Array.isArray(rows) && rows.length > 0;
}

function sectionReasonText(reason: string): string {
  return SECTION_REASON_LABELS[reason] ?? "无法解析该板块";
}

/** 空值统一 --；绝不把 null/undefined/NaN 渲染出来。 */
function cellText(value: unknown): string {
  if (value === null || value === undefined) return "--";
  const text = typeof value === "string" ? value : String(value);
  if (!text.trim() || text === "NaN" || text === "null") return "--";
  return text;
}

function directionText(value: unknown): string {
  const key = String(value ?? "").trim().toUpperCase();
  if (DIRECTION_LABELS[key]) return DIRECTION_LABELS[key];
  if (["多", "买", "BUY", "B", "多头", "买入"].includes(key)) return "多";
  if (["空", "卖", "SELL", "S", "空头", "卖出"].includes(key)) return "空";
  return "未知";
}

function offsetText(value: unknown): string {
  const key = String(value ?? "").trim().toUpperCase().replaceAll(" ", "_");
  if (OFFSET_LABELS[key]) return OFFSET_LABELS[key];
  if (["开", "开仓", "O"].includes(key)) return "开仓";
  if (["平", "平仓", "C"].includes(key)) return "平仓";
  if (["平今", "平今仓"].includes(key)) return "平今";
  if (["平昨", "平昨仓"].includes(key)) return "平昨";
  return "未知";
}

function tableColumns(key: SectionKey): SectionColumn[] {
  return SECTION_COLUMNS[key];
}

function sectionRows(key: SectionKey): SettlementSectionRow[] {
  const section = detail.value?.sections?.[key];
  if (!section || !("rows" in section)) return [];
  return Array.isArray(section.rows) ? section.rows : [];
}

function fundsItems(): SettlementFundItem[] {
  const items = detail.value?.sections?.funds?.items;
  return Array.isArray(items) ? items : [];
}

/** funds 板块 parsed 且有明细时，其内容是对账摘要的超集，摘要不再重复展示。 */
const fundsAvailable = computed(() => {
  const funds = detail.value?.sections?.funds;
  return funds?.status === "parsed" && fundsItems().length > 0;
});

/**
 * 对账资金摘要可见性：加载中隐藏避免切换记录闪动；funds 可用时隐藏避免与
 * 结算单资金状况重复；funds 不可用（legacy/404/snapshot/raw_missing/unparsed）时回退展示。
 */
const reconcileCashVisible = computed(
  () => !detailLoading.value && !fundsAvailable.value,
);

function cellValue(row: SettlementSectionRow, key: string): string {
  const value = (row as Record<string, unknown>)[key];
  if (key === "direction") return directionText(value);
  if (key === "offset") return offsetText(value);
  return cellText(value);
}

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
    total.value = 0;
    error.value = `交易账号加载失败：${errorText(accounts.error)}`;
    loading.value = false;
    return;
  }
  const accountId = selectedAccountId.value;
  const ownerId = viewingOther.value ? ownerScope.ownerId : null;
  const aggregate = aggregateView.value;
  // W3-07：本人“当前激活账号”视图无激活账号不发结算请求；全部账号视图不需要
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
    // 失败清空旧数据并展示错误 + 重试（W3-03）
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
            <div class="record-filters">
              <n-select
                v-if="!viewingOther"
                :value="listScope"
                :options="accountOptions"
                size="small"
                data-testid="settlements-scope"
                @update:value="onListScopeChange"
              />
              <n-date-picker
                :value="recordRange"
                type="daterange"
                size="small"
                clearable
                data-testid="settlements-record-range"
                @update:value="onRecordRangeChange"
              />
            </div>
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
              <div v-if="total > 0" class="record-footer">
                <span class="pager-total num" data-testid="settlements-total">共 {{ total }} 条</span>
                <n-pagination
                  size="small"
                  :page="page"
                  :page-size="pageSize"
                  :item-count="total"
                  :page-slot="3"
                  data-testid="settlements-pagination"
                  @update:page="onPageChange"
                />
                <n-select
                  :value="pageSize"
                  :options="pageSizeOptions"
                  size="tiny"
                  style="width: 104px"
                  data-testid="settlements-page-size"
                  @update:value="onPageSizeChange"
                />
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
                <n-space :size="8" align="center">
                  <n-button
                    v-if="exportVisible"
                    size="small"
                    data-testid="settlement-export"
                    :loading="exporting"
                    :disabled="!exportable"
                    :title="exportable ? '下载 CSV（UTF-8 BOM · 17 列中文表头）' : '该结算单没有可导出的板块或持仓'"
                    @click="exportDetailCsv"
                  >
                    导出 CSV
                  </n-button>
                  <n-tag :bordered="false" :type="selected.diff_summary.ok ? 'success' : 'error'">
                    {{ selected.diff_summary.ok ? "对账通过" : "存在差异" }}
                  </n-tag>
                </n-space>
              </div>

              <div
                v-if="exportVisible && !exportable"
                class="muted export-hint"
                data-testid="settlement-export-hint"
              >
                无可导出内容
              </div>

              <n-alert
                v-if="exportError"
                type="error"
                :bordered="false"
                class="page-alert"
                data-testid="settlement-export-error"
              >
                {{ exportError }}
              </n-alert>

              <n-collapse class="detail-collapse">
                <n-collapse-item title="结算详情（对账差异）" name="detail">
                  <div class="metrics sub-metrics">
                    <div class="metric"><div class="metric-label">结算权益</div><div class="metric-value small num">{{ selected.diff_summary.equity ?? "--" }}</div></div>
                    <div class="metric"><div class="metric-label">本地持仓</div><div class="metric-value small num">{{ selected.diff_summary.local_position_count ?? "--" }}</div></div>
                    <div class="metric"><div class="metric-label">结算持仓</div><div class="metric-value small num">{{ selected.diff_summary.settlement_position_count ?? "--" }}</div></div>
                    <div class="metric"><div class="metric-label">差异</div><div class="metric-value small num" :class="selectedDiff.length ? 'text-up' : 'text-flat'">{{ selectedDiff.length }}</div></div>
                  </div>

                  <div v-if="reconcileCashVisible" data-testid="settlement-reconcile-cash">
                    <div class="section-label">对账资金摘要</div>
                    <div class="cash-list">
                      <span v-for="(value, key) in selected.diff_summary.cash ?? {}" :key="key" class="cash-item num">
                        {{ cashLabel(key) }}：{{ value }}
                      </span>
                      <span v-if="!Object.keys(selected.diff_summary.cash ?? {}).length" class="muted">无对账资金字段</span>
                    </div>
                  </div>

                  <div class="section-label">持仓差异</div>
                  <div v-if="selectedDiff.length" class="diff-list">
                    <div v-for="(diff, index) in selectedDiff" :key="index" class="diff-item">{{ diff }}</div>
                  </div>
                  <n-empty v-else description="本地持仓与结算持仓一致" />
                </n-collapse-item>
              </n-collapse>

              <!-- Wave S2-C：结构化板块。只展示 parsed 且有内容的板块；旧行/快照显式降级。 -->
              <div class="sections" data-testid="settlement-sections">
                <n-spin :show="detailLoading">
                  <div
                    v-if="detailLoading"
                    class="muted section-loading"
                    data-testid="settlement-sections-loading"
                  >
                    加载完整板块…
                  </div>
                  <n-alert
                    v-if="detailError"
                    type="error"
                    :bordered="false"
                    class="page-alert"
                    data-testid="settlement-detail-error"
                  >
                    <div class="alert-row">
                      <span>完整板块加载失败：{{ detailError }}</span>
                      <n-button size="tiny" tertiary data-testid="settlement-detail-retry" @click="loadDetail">
                        重试
                      </n-button>
                    </div>
                  </n-alert>
                  <n-alert
                    v-else-if="detailLegacy"
                    type="info"
                    :bordered="false"
                    class="page-alert"
                    data-testid="settlement-detail-legacy"
                  >
                    历史记录仅保留对账摘要，无完整板块。
                  </n-alert>
                  <template v-else-if="detail">
                    <n-alert
                      v-if="detail.sections_status === 'legacy_missing'"
                      type="info"
                      :bordered="false"
                      class="page-alert"
                      data-testid="settlement-sections-legacy"
                    >
                      历史记录仅保留对账摘要，无完整板块。
                    </n-alert>
                    <n-alert
                      v-if="detail.sections_status === 'raw_missing'"
                      type="warning"
                      :bordered="false"
                      class="page-alert"
                      data-testid="settlement-sections-raw-missing"
                    >
                      原始结算单未留存（JSON 归一化导入），无法展示完整板块；以下为导入时归一化的结构化数据。
                    </n-alert>
                    <n-alert
                      v-if="detail.sections_status === 'snapshot_only'"
                      type="warning"
                      :bordered="false"
                      class="page-alert"
                      data-testid="settlement-sections-snapshot"
                    >
                      该记录来自自动快照，未保留原文；以下为导入时归一化的结构化数据。
                    </n-alert>
                    <n-alert
                      v-if="detail.sections_status === 'partial'"
                      type="warning"
                      :bordered="false"
                      class="page-alert"
                      data-testid="settlement-sections-partial"
                    >
                      部分板块未能解析，已解析板块照常展示；未解析原因见下。
                    </n-alert>
                    <n-alert
                      v-for="warning in unparsedSections"
                      :key="warning.key"
                      type="warning"
                      :bordered="false"
                      class="page-alert"
                      :data-testid="`settlement-unparsed-${warning.key}`"
                    >
                      {{ warning.label }}未能解析：{{ warning.reason }}
                    </n-alert>
                    <div
                      v-if="sectionsDerived"
                      class="muted derived-note"
                      data-testid="settlement-derived-note"
                    >
                      持仓明细（来自导入留档）：仅用于展示与导出，不代表本次对账口径。
                    </div>

                    <div
                      v-if="visibleSections.length"
                      class="sections-head"
                    >
                      <span class="section-label">结算单板块</span>
                    </div>

                    <n-collapse
                      v-if="visibleSections.length"
                      :key="detail.id"
                      class="section-collapse"
                      display-directive="show"
                      :default-expanded-names="visibleSections.length ? [visibleSections[0].key] : []"
                    >
                      <n-collapse-item
                        v-for="section in visibleSections"
                        :key="section.key"
                        :name="section.key"
                        :title="section.label"
                        :data-testid="`settlement-section-${section.key}`"
                      >
                        <div class="section-table-wrap">
                          <table v-if="section.key === 'funds'" class="section-table">
                            <thead>
                              <tr>
                                <th>项目</th>
                                <th class="numeric">金额</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr
                                v-for="(item, index) in fundsItems()"
                                :key="`${item.key ?? item.label ?? 'item'}-${index}`"
                              >
                                <td>{{ cellText(item.label) }}</td>
                                <td class="numeric num">{{ cellText(item.value) }}</td>
                              </tr>
                            </tbody>
                          </table>
                          <table v-else class="section-table">
                            <thead>
                              <tr>
                                <th
                                  v-for="column in tableColumns(section.key)"
                                  :key="column.key"
                                  :class="{ numeric: column.numeric }"
                                >
                                  {{ column.label }}
                                </th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(row, index) in sectionRows(section.key)" :key="index">
                                <td
                                  v-for="column in tableColumns(section.key)"
                                  :key="column.key"
                                  :class="{ numeric: column.numeric, num: column.numeric }"
                                >
                                  {{ cellValue(row, column.key) }}
                                </td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </n-collapse-item>
                    </n-collapse>
                    <n-empty
                      v-else
                      class="section-empty"
                      description="暂无可展示的结构化板块"
                      data-testid="settlement-sections-empty"
                    />
                  </template>
                </n-spin>
              </div>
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
.record-filters { display: flex; flex-direction: column; gap: 8px; margin-bottom: 10px; }
.record-filters :deep(.n-date-picker) { width: 100%; }
.record-footer { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); }
.pager-total { margin-right: auto; font-size: 11px; color: var(--text-tertiary); }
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
.sections { margin-top: 0; }
/* 两个独立 n-collapse 拼接：上方补一个分组标题，不跨容器补 border/padding。 */
.sections-head { display: flex; align-items: baseline; gap: 8px; margin: 16px 0 4px; }
.sections-head .section-label { margin: 0; font-weight: 600; }
.section-collapse { margin-top: 0; }
.section-empty { padding: 20px 0; }
.section-loading { padding: 16px 0; }
.derived-note { margin: -2px 0 8px; }
.export-hint { font-size: 11px; }
.section-table-wrap {
  max-height: 320px;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: 8px;
}
.section-table { width: 100%; min-width: 480px; border-collapse: collapse; font-size: 12px; }
.section-table th,
.section-table td { padding: 6px 8px; border-bottom: 1px solid var(--border); white-space: nowrap; text-align: left; }
.section-table th { position: sticky; top: 0; z-index: 1; background: var(--bg-surface-2); color: var(--text-tertiary); font-weight: 500; }
.section-table td.numeric,
.section-table th.numeric { text-align: right; }
.section-table tbody tr:last-child td { border-bottom: none; }
.section-table tbody tr:hover { background: var(--bg-hover); }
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
