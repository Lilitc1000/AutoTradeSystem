<script setup lang="ts">
/** 成本配置页（Wave RC-C1，设计 §10/§13 W-RC-C14）：品种级费率版本（只读 + admin 新增）。
 *
 *  关键约束：
 *  - 数据来源：`/api/market/instruments` 提供品种范围（含交易所），逐品种取
 *    `GET /api/cost-profiles/{symbol}/versions`（新→旧，[0] 即当前版本）。
 *    未配置品种是合法状态（fail-closed），不伪造默认行；
 *  - 新增版本只允许 admin；表单是结构化字段，禁止 JSON 文本域。前端校验必填/
 *    非负/日期/保证金率区间/滑点互斥，后端仍做最终校验（409 重叠、422 不完整）；
 *  - `source=EXCHANGE_DEFAULT` 必须显眼提示“交易所标准 + 0.01 元/手、保证金交易所、
 *    滑点 0”，避免把基准值误当已校准的实盘费率；
 *  - 费率口径可读：成交额比例显示“0.01%（成交额 · 万1）”，固定费显示“3 元/手”，
 *    缺桶显示“未配置（fail-closed）”，不得用 `—` 混淆“不适用”；
 *  - 错误文案走 `errorText`，页面不得直出 `{detail:{code,...}}` 原始 JSON；
 *  - 版本请求按品种并发（限 6），sessionStorage 缓存 60s，账号/刷新用序号丢弃旧响应；
 *    写成功后只刷新该品种；列表分批渲染，避免 86 品种一次全量挂载。
 */
import { computed, onMounted, reactive, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NDatePicker,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSkeleton,
  NSpace,
  NTag,
  useMessage,
} from "naive-ui";
import {
  costProfilesApi,
  type CommissionMode,
  type CostProfileCreatePayload,
  type CostProfileVersionView,
  type CostSource,
  type SlippageMode,
} from "../api/cost_profiles";
import { marketApi } from "../api/market";
import { errorText } from "../lib/errors";
import { localReceiveTime } from "../lib/time_display";
import { useAuthStore } from "../stores/auth";

interface CostRow {
  symbol: string;
  name: string | null;
  exchange: string;
  /** 新→旧；versions[0] 即当前生效版本。 */
  versions: CostProfileVersionView[];
}

interface InstrumentLite {
  symbol: string;
  name: string;
  exchange: string;
}

type NumericField =
  | "open_per_lot"
  | "open_rate"
  | "close_per_lot"
  | "close_rate"
  | "close_today_per_lot"
  | "close_today_rate"
  | "close_yesterday_per_lot"
  | "close_yesterday_rate"
  | "broker_per_lot_fee"
  | "broker_rate"
  | "min_commission_per_order"
  | "margin_broker_rate"
  | "margin_holiday_rate"
  | "margin_holiday_multiplier";

interface FormState {
  symbol: string;
  effective_from: string;
  exchange: string;
  commission_mode: CommissionMode;
  source: CostSource;
  open_per_lot: string;
  open_rate: string;
  close_per_lot: string;
  close_rate: string;
  close_today_per_lot: string;
  close_today_rate: string;
  close_yesterday_per_lot: string;
  close_yesterday_rate: string;
  broker_per_lot_fee: string;
  broker_rate: string;
  min_commission_per_order: string;
  margin_exchange_rate: string;
  margin_broker_rate: string;
  margin_holiday_rate: string;
  margin_holiday_multiplier: string;
  slippage_mode: SlippageMode;
  slippage_value: string;
  note: string;
}

type FeeBucket = "open" | "close" | "close_today" | "close_yesterday";

interface FeeCell {
  text: string;
  /** true = 该桶未配置（fail-closed），需要警示色。 */
  missing: boolean;
}

const FEE_BUCKETS: { key: FeeBucket; label: string }[] = [
  { key: "open", label: "开仓" },
  { key: "close", label: "平仓" },
  { key: "close_today", label: "平今" },
  { key: "close_yesterday", label: "平昨" },
];

const message = useMessage();
const auth = useAuthStore();
const isAdmin = computed(() => auth.user?.role === "admin");

const rows = ref<CostRow[]>([]);
const instruments = ref<InstrumentLite[]>([]);
const failedSymbols = ref<Set<string>>(new Set());
const loading = ref(false);
const error = ref<string | null>(null);
const partialWarning = ref<string | null>(null);
const failedCount = ref(0);
const expanded = ref<string | null>(null);
const showCreate = ref(false);
const saving = ref(false);
const formError = ref<string | null>(null);
const search = ref("");
const onlyMissing = ref(false);
const renderCount = ref(24);

const fieldErrors = reactive<Record<string, string>>({});

let _loadSeq = 0;
let _nameBySymbol: Record<string, string> = {};
let _exchangeBySymbol: Record<string, string> = {};

const modeOptions: { label: string; value: CommissionMode }[] = [
  { label: "按手（元/手）", value: "PER_LOT" },
  { label: "按成交额（比例）", value: "BY_NOTIONAL" },
  { label: "按手 + 按成交额", value: "PER_LOT_PLUS_NOTIONAL" },
];
const sourceOptions: { label: string; value: CostSource }[] = [
  { label: "交易所基准（EXCHANGE_DEFAULT）", value: "EXCHANGE_DEFAULT" },
  { label: "交易所规则（EXCHANGE_RULE）", value: "EXCHANGE_RULE" },
  { label: "券商结算单（BROKER_SETTLEMENT）", value: "BROKER_SETTLEMENT" },
  { label: "手工录入（MANUAL）", value: "MANUAL" },
];
const slippageOptions: { label: string; value: SlippageMode }[] = [
  { label: "无（0）", value: "NONE" },
  { label: "按跳（TICKS）", value: "TICKS" },
  { label: "按 bps", value: "BPS" },
];

function blankForm(symbol = ""): FormState {
  return {
    symbol,
    effective_from: "",
    exchange: symbol ? exchangeFor(symbol) : "",
    commission_mode: "PER_LOT",
    source: "MANUAL",
    open_per_lot: "0",
    open_rate: "0",
    close_per_lot: "0",
    close_rate: "0",
    close_today_per_lot: "",
    close_today_rate: "",
    close_yesterday_per_lot: "",
    close_yesterday_rate: "",
    broker_per_lot_fee: "0.01",
    broker_rate: "",
    min_commission_per_order: "",
    margin_exchange_rate: "",
    margin_broker_rate: "",
    margin_holiday_rate: "",
    margin_holiday_multiplier: "",
    slippage_mode: "NONE",
    slippage_value: "0",
    note: "",
  };
}

const form = reactive<FormState>(blankForm());

/** 品种名称/版本请求并发上限：86 品种全量查询不能一次性打满浏览器连接池。 */
const LOAD_CONCURRENCY = 6;
/** 版本查询缓存：60s 内切页/返回不重复打 86 个请求。 */
const CACHE_KEY = "ats-cost-profiles:v1";
const CACHE_TTL_MS = 60_000;
/** 初始渲染卡片数；其余按“加载更多”分批挂载。 */
const PAGE_SIZE = 24;

interface CostCache {
  ts: number;
  versions: Record<string, CostProfileVersionView[]>;
}

function readCache(): CostCache | null {
  try {
    const raw = sessionStorage.getItem(CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as CostCache;
    if (typeof parsed?.ts !== "number" || !parsed.versions) return null;
    if (Date.now() - parsed.ts > CACHE_TTL_MS) return null;
    return parsed;
  } catch {
    // 隐私模式/存储损坏：降级为不缓存。
    return null;
  }
}

function writeCache(versions: Record<string, CostProfileVersionView[]>) {
  try {
    sessionStorage.setItem(CACHE_KEY, JSON.stringify({ ts: Date.now(), versions }));
  } catch {
    // sessionStorage 不可用或超额时静默降级。
  }
}

function updateCachedSymbol(symbol: string, versions: CostProfileVersionView[]) {
  const cached = readCache();
  if (!cached) return;
  cached.versions[symbol] = versions;
  writeCache(cached.versions);
}

async function mapLimit<T, R>(
  items: T[],
  limit: number,
  fn: (item: T) => Promise<R>,
): Promise<R[]> {
  const out = new Array<R>(items.length);
  let index = 0;
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    for (;;) {
      const i = index;
      index += 1;
      if (i >= items.length) return;
      out[i] = await fn(items[i]);
    }
  });
  await Promise.all(workers);
  return out;
}

async function load(force = false) {
  const seq = ++_loadSeq;
  loading.value = true;
  error.value = null;
  partialWarning.value = null;
  try {
    const { instruments: list } = await marketApi.instruments();
    if (seq !== _loadSeq) return;
    _nameBySymbol = {};
    _exchangeBySymbol = {};
    const seen = new Set<string>();
    const nextInstruments: InstrumentLite[] = [];
    for (const item of list) {
      if (!item.symbol || seen.has(item.symbol)) continue;
      seen.add(item.symbol);
      nextInstruments.push({
        symbol: item.symbol,
        name: item.name ?? "",
        exchange: item.exchange ?? "",
      });
      _nameBySymbol[item.symbol] = item.name ?? "";
      _exchangeBySymbol[item.symbol] = item.exchange ?? "";
    }
    nextInstruments.sort((a, b) => a.symbol.localeCompare(b.symbol));
    instruments.value = nextInstruments;
    const unique = nextInstruments.map((item) => item.symbol);
    if (unique.length === 0) {
      rows.value = [];
      failedSymbols.value = new Set();
      failedCount.value = 0;
      expanded.value = null;
      return;
    }

    const cached = force ? null : readCache();
    const versionsMap: Record<string, CostProfileVersionView[]> = cached
      ? { ...cached.versions }
      : {};
    const freshFailures = new Set<string>();
    const need = unique.filter((symbol) => !(symbol in versionsMap));
    const results = await mapLimit(need, LOAD_CONCURRENCY, async (symbol) => {
      try {
        const res = await costProfilesApi.versions(symbol);
        return { symbol, versions: res.versions, failure: null as unknown };
      } catch (e) {
        return { symbol, versions: [] as CostProfileVersionView[], failure: e };
      }
    });
    if (seq !== _loadSeq) return;

    const fresh: Record<string, CostProfileVersionView[]> = {};
    for (const item of results) {
      if (item.failure !== null) {
        freshFailures.add(item.symbol);
        continue;
      }
      versionsMap[item.symbol] = item.versions;
      fresh[item.symbol] = item.versions;
    }
    if (Object.keys(fresh).length > 0) writeCache(versionsMap);

    const next: CostRow[] = [];
    const failed = new Set<string>();
    let firstFailure: unknown = null;
    for (const symbol of unique) {
      if (freshFailures.has(symbol)) {
        failed.add(symbol);
        firstFailure = firstFailure ?? results.find((r) => r.symbol === symbol)?.failure;
        continue;
      }
      const versions = versionsMap[symbol];
      if (!versions) {
        failed.add(symbol);
        continue;
      }
      if (versions.length === 0) continue;
      next.push({
        symbol,
        name: _nameBySymbol[symbol] || null,
        exchange: versions[0].exchange || _exchangeBySymbol[symbol] || "",
        versions,
      });
    }

    failedSymbols.value = failed;
    failedCount.value = failed.size;
    if (failed.size > 0 && next.length === 0) {
      error.value = errorText(firstFailure);
      if (rows.value.length === 0) {
        rows.value = [];
        expanded.value = null;
      }
      return;
    }
    rows.value = next;
    if (expanded.value !== null && !next.some((row) => row.symbol === expanded.value)) {
      expanded.value = null;
    }
    if (failed.size > 0) {
      partialWarning.value = `${failed.size} 个品种的成本版本加载失败，已隐藏；可重试。`;
    } else {
      updateMissingWarning();
    }
  } catch (e) {
    if (seq !== _loadSeq) return;
    error.value = errorText(e);
  } finally {
    if (seq === _loadSeq) loading.value = false;
  }
}

/* ---------------- 筛选与分批渲染 ---------------- */

const configuredSymbols = computed(() => new Set(rows.value.map((row) => row.symbol)));

const unconfigured = computed(() =>
  instruments.value.filter(
    (item) => !configuredSymbols.value.has(item.symbol) && !failedSymbols.value.has(item.symbol),
  ),
);

const summary = computed(() => {
  let calibrated = 0;
  let baseline = 0;
  for (const row of rows.value) {
    const source = row.versions[0]?.source;
    if (source === "BROKER_SETTLEMENT") calibrated += 1;
    else if (source === "EXCHANGE_DEFAULT") baseline += 1;
  }
  return {
    calibrated,
    baseline,
    missing: unconfigured.value.length,
    failed: failedCount.value,
  };
});

function matchesQuery(symbol: string, name: string | null, exchange: string, query: string): boolean {
  if (!query) return true;
  const haystack = `${symbol} ${name ?? ""} ${exchange}`.toLowerCase();
  return haystack.includes(query);
}

const filteredRows = computed(() => {
  const query = search.value.trim().toLowerCase();
  return rows.value.filter((row) => matchesQuery(row.symbol, row.name, row.exchange, query));
});

const filteredMissing = computed(() => {
  const query = search.value.trim().toLowerCase();
  return unconfigured.value.filter((item) =>
    matchesQuery(item.symbol, item.name, item.exchange, query),
  );
});

/** 默认只显示已配置；勾选“仅看未配置”或有搜索词时展示未配置品种（可发现）。 */
const showMissingRows = computed(() => onlyMissing.value || search.value.trim() !== "");

const visibleConfigured = computed(() =>
  onlyMissing.value ? [] : filteredRows.value.slice(0, renderCount.value),
);

const visibleMissing = computed(() => {
  if (!showMissingRows.value) return [];
  const budget = Math.max(0, renderCount.value - visibleConfigured.value.length);
  return filteredMissing.value.slice(0, budget);
});

const totalItems = computed(
  () =>
    (onlyMissing.value ? 0 : filteredRows.value.length) +
    (showMissingRows.value ? filteredMissing.value.length : 0),
);

const hasMore = computed(() => totalItems.value > renderCount.value);
const hasVisible = computed(
  () => visibleConfigured.value.length > 0 || visibleMissing.value.length > 0,
);

watch([search, onlyMissing], () => {
  renderCount.value = PAGE_SIZE;
});

/** 未配置提示随 rows 变化（新增成功后同步），失败态由 load 自己写文案。 */
function updateMissingWarning() {
  if (failedCount.value > 0) return;
  const count = unconfigured.value.length;
  partialWarning.value =
    count > 0
      ? `另有 ${count} 个品种尚未配置成本版本（fail-closed），管理员可补录。`
      : null;
}

function loadMore() {
  renderCount.value += PAGE_SIZE;
}

/* ---------------- 展开/表单入口 ---------------- */

function toggleHistory(symbol: string) {
  expanded.value = expanded.value === symbol ? null : symbol;
}

function latestEffectiveFrom(symbol: string): string | null {
  const row = rows.value.find((item) => item.symbol === symbol);
  return row ? row.versions[0].effective_from : null;
}

const symbolOptions = computed(() =>
  instruments.value.map((item) => ({
    label: `${item.symbol} ${item.name} · ${item.exchange}`,
    value: item.symbol,
  })),
);

function exchangeFor(symbol: string): string {
  const row = rows.value.find((item) => item.symbol === symbol);
  if (row?.versions[0]?.exchange) return row.versions[0].exchange;
  return _exchangeBySymbol[symbol] ?? "";
}

function openCreate(symbol = "") {
  formError.value = null;
  clearFieldErrors();
  Object.assign(form, blankForm(symbol));
  showCreate.value = true;
}

function closeCreate() {
  if (saving.value) return;
  showCreate.value = false;
}

function onSymbolChange(value: string | null) {
  form.symbol = value ?? "";
  form.exchange = form.symbol ? exchangeFor(form.symbol) : "";
  delete fieldErrors.symbol;
  delete fieldErrors.exchange;
  delete fieldErrors.effective_from;
}

function onEffectiveFromChange(value: string | null) {
  form.effective_from = value ?? "";
  delete fieldErrors.effective_from;
}

function onModeChange(mode: CommissionMode) {
  form.commission_mode = mode;
  if (mode === "PER_LOT") {
    form.open_rate = "0";
    form.close_rate = "0";
    form.close_today_rate = form.close_today_rate === "" ? "" : "0";
    form.close_yesterday_rate = form.close_yesterday_rate === "" ? "" : "0";
  } else if (mode === "BY_NOTIONAL") {
    form.open_per_lot = "0";
    form.close_per_lot = "0";
    form.close_today_per_lot = form.close_today_per_lot === "" ? "" : "0";
    form.close_yesterday_per_lot = form.close_yesterday_per_lot === "" ? "" : "0";
  }
}

function onSlippageModeChange(mode: SlippageMode) {
  form.slippage_mode = mode;
  if (mode === "NONE") {
    form.slippage_value = "0";
  } else if (form.slippage_value.trim() === "0") {
    form.slippage_value = "";
  }
}

/* ---------------- 展示格式化 ---------------- */

function modeText(mode: CommissionMode): string {
  switch (mode) {
    case "PER_LOT":
      return "按手";
    case "BY_NOTIONAL":
      return "按成交额";
    case "PER_LOT_PLUS_NOTIONAL":
      return "按手 + 按额";
    default:
      return String(mode);
  }
}

function sourceText(source: CostSource): string {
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
      return String(source);
  }
}

/** 校准状态：把“来源”翻译成用户能判断费率是否可信的短语。 */
function calibrationText(source: CostSource): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "基准未校准";
    case "EXCHANGE_RULE":
      return "规则";
    case "BROKER_SETTLEMENT":
      return "已校准";
    case "MANUAL":
      return "手工";
    default:
      return String(source);
  }
}

/** 语义色令牌：基准=warn，已校准=success（不是跌绿），规则=accent，手工=中性。 */
function calibrationTone(source: CostSource): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "source-warn";
    case "EXCHANGE_RULE":
      return "source-info";
    case "BROKER_SETTLEMENT":
      return "source-success";
    default:
      return "source-neutral";
  }
}

/** 去掉 Decimal 字符串的无意义尾零（仅在小数点时处理，避免把 100 变成 1）。 */
function trimDecimal(value: string): string {
  if (!value.includes(".")) return value;
  return value.replace(/0+$/, "").replace(/\.$/, "");
}

function fixedFeeText(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "未配置（fail-closed）";
  return `${trimDecimal(String(value))} 元/手`;
}

/** 比例费率 → “0.01%（成交额 · 万1）”；不再裸展示 0.0001。 */
function rateText(value: string): string {
  const num = Number(value);
  if (!Number.isFinite(num)) return `${value}（成交额）`;
  const pct = Number((num * 100).toFixed(6));
  const wan = Number((num * 10000).toFixed(6));
  return `${pct}%（成交额 · 万${trimDecimal(String(wan))}）`;
}

function ratePct(value: string | null): string {
  if (value === null || value === "") return "--";
  const num = Number(value);
  if (!Number.isFinite(num)) return value;
  return `${Number((num * 100).toFixed(4))}%`;
}

const BUCKET_FIELDS: Record<FeeBucket, { perLot: NumericField; rate: NumericField }> = {
  open: { perLot: "open_per_lot", rate: "open_rate" },
  close: { perLot: "close_per_lot", rate: "close_rate" },
  close_today: { perLot: "close_today_per_lot", rate: "close_today_rate" },
  close_yesterday: { perLot: "close_yesterday_per_lot", rate: "close_yesterday_rate" },
};

/** 桶展示：按手续费模式判断字段是否适用；适用但为空 → fail-closed 警示。 */
function bucketCell(profile: CostProfileVersionView, bucket: FeeBucket): FeeCell {
  const field = BUCKET_FIELDS[bucket];
  const usePerLot = profile.commission_mode !== "BY_NOTIONAL";
  const useRate = profile.commission_mode !== "PER_LOT";
  const perLot = usePerLot ? profile[field.perLot] : null;
  const rate = useRate ? profile[field.rate] : null;
  const hasPerLot = perLot !== null && perLot !== "";
  const hasRate = rate !== null && rate !== "";

  if (usePerLot && !useRate) {
    return hasPerLot
      ? { text: fixedFeeText(perLot), missing: false }
      : { text: "未配置（fail-closed）", missing: true };
  }
  if (!usePerLot) {
    return hasRate
      ? { text: rateText(rate as string), missing: false }
      : { text: "未配置（fail-closed）", missing: true };
  }

  const parts: string[] = [];
  if (hasPerLot) parts.push(fixedFeeText(perLot));
  if (hasRate) parts.push(rateText(rate as string));
  if (parts.length === 0) return { text: "未配置（fail-closed）", missing: true };
  if (!hasPerLot || !hasRate) {
    parts.push("未配置（fail-closed）");
    return { text: parts.join(" + "), missing: true };
  }
  return { text: parts.join(" + "), missing: false };
}

function brokerFeeText(value: string | null): string {
  if (value === null || value === "") return "0 元/手（未设置）";
  return `${trimDecimal(String(value))} 元/手`;
}

function marginText(profile: CostProfileVersionView): string {
  const parts = [`交易所 ${ratePct(profile.margin_exchange_rate)}`];
  if (profile.margin_broker_rate) parts.push(`券商 ${ratePct(profile.margin_broker_rate)}`);
  if (profile.margin_holiday_rate) parts.push(`节假日 ${ratePct(profile.margin_holiday_rate)}`);
  return parts.join(" / ");
}

function slippageText(profile: CostProfileVersionView): string {
  if (profile.slippage_mode === "NONE") return "无（0）";
  const value = trimDecimal(String(profile.slippage_value ?? "0"));
  return profile.slippage_mode === "TICKS" ? `${value} 跳` : `${value} bps`;
}

function noteText(note: string | null): string {
  if (!note) return "无";
  return note.length > 120 ? `${note.slice(0, 120)}…` : note;
}

/* ---------------- 表单校验 ---------------- */

const DECIMAL_RE = /^\d+(\.\d+)?$/;

function validDate(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const [year, month, day] = value.split("-").map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  return (
    date.getUTCFullYear() === year &&
    date.getUTCMonth() === month - 1 &&
    date.getUTCDate() === day
  );
}

function dateKeyFromTs(ts: number): string {
  const date = new Date(ts);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** 生效日必须晚于该品种最新版本日（含当天都不允许覆盖/乱序）。 */
function isDateDisabled(ts: number): boolean {
  const latest = form.symbol ? latestEffectiveFrom(form.symbol) : null;
  if (latest === null) return false;
  return dateKeyFromTs(ts) <= latest;
}

function clearFieldErrors() {
  for (const key of Object.keys(fieldErrors)) delete fieldErrors[key];
}

function setFieldError(key: string, messageText: string) {
  if (!fieldErrors[key]) fieldErrors[key] = messageText;
}

function status(key: string): "error" | undefined {
  return fieldErrors[key] ? "error" : undefined;
}

function feedback(key: string): string | undefined {
  return fieldErrors[key];
}

const NON_NEGATIVE_FIELDS: { key: NumericField; label: string }[] = [
  { key: "open_per_lot", label: "开仓每手费" },
  { key: "open_rate", label: "开仓费率" },
  { key: "close_per_lot", label: "平仓每手费" },
  { key: "close_rate", label: "平仓费率" },
  { key: "close_today_per_lot", label: "平今每手费" },
  { key: "close_today_rate", label: "平今费率" },
  { key: "close_yesterday_per_lot", label: "平昨每手费" },
  { key: "close_yesterday_rate", label: "平昨费率" },
  { key: "broker_per_lot_fee", label: "券商每手加收" },
  { key: "broker_rate", label: "券商按额加收" },
  { key: "min_commission_per_order", label: "单笔最低手续费" },
  { key: "margin_broker_rate", label: "券商保证金率" },
  { key: "margin_holiday_rate", label: "节假日保证金率" },
  { key: "margin_holiday_multiplier", label: "节假日保证金倍数" },
];

function validateForm(): boolean {
  clearFieldErrors();
  const symbol = form.symbol.trim();
  if (!symbol) setFieldError("symbol", "请选择品种代码");
  if (!form.exchange.trim()) setFieldError("exchange", "未识别交易所，请重新选择品种");
  if (!form.effective_from.trim()) {
    setFieldError("effective_from", "请选择生效日");
  } else if (!validDate(form.effective_from)) {
    setFieldError("effective_from", "生效日格式应为 YYYY-MM-DD");
  } else {
    const latest = latestEffectiveFrom(symbol);
    if (latest !== null && form.effective_from <= latest) {
      setFieldError("effective_from", `生效日必须晚于 ${symbol} 最新版本 ${latest}（不允许覆盖/乱序）`);
    }
  }

  for (const field of NON_NEGATIVE_FIELDS) {
    const value = form[field.key].trim();
    if (value !== "" && !DECIMAL_RE.test(value)) {
      setFieldError(field.key, `${field.label}必须是非负数字`);
    }
  }

  const exchangeRate = Number(form.margin_exchange_rate);
  if (!form.margin_exchange_rate.trim()) {
    setFieldError("margin_exchange_rate", "请填写交易所保证金率（比例 0-1）");
  } else if (!(exchangeRate > 0 && exchangeRate <= 1)) {
    setFieldError(
      "margin_exchange_rate",
      "交易所保证金率必须在 (0, 1] 之间，例如 0.12 表示 12%",
    );
  }
  if (form.margin_broker_rate.trim() !== "" && !fieldErrors.margin_broker_rate) {
    const brokerRate = Number(form.margin_broker_rate);
    if (!(brokerRate > 0 && brokerRate <= 1)) {
      setFieldError("margin_broker_rate", "券商保证金率必须在 (0, 1] 之间");
    } else if (exchangeRate > 0 && brokerRate < exchangeRate) {
      setFieldError("margin_broker_rate", "券商保证金率不能低于交易所保证金率");
    }
  }
  if (form.margin_holiday_rate.trim() !== "" && !fieldErrors.margin_holiday_rate) {
    const holidayRate = Number(form.margin_holiday_rate);
    if (!(holidayRate > 0 && holidayRate <= 1)) {
      setFieldError("margin_holiday_rate", "节假日保证金率必须在 (0, 1] 之间");
    }
  }
  if (form.margin_holiday_multiplier.trim() !== "" && !fieldErrors.margin_holiday_multiplier) {
    if (Number(form.margin_holiday_multiplier) <= 0) {
      setFieldError("margin_holiday_multiplier", "节假日保证金倍数必须大于 0");
    }
  }

  if (form.slippage_mode === "NONE") {
    if (form.slippage_value.trim() !== "" && Number(form.slippage_value) !== 0) {
      setFieldError("slippage_value", "滑点为“无”时数值必须为 0");
    }
  } else if (form.slippage_mode === "TICKS") {
    if (!/^\d+$/.test(form.slippage_value.trim()) || Number(form.slippage_value) <= 0) {
      setFieldError("slippage_value", "按跳滑点必须填写大于 0 的整数");
    }
  } else if (
    !DECIMAL_RE.test(form.slippage_value.trim()) ||
    Number(form.slippage_value) <= 0
  ) {
    setFieldError("slippage_value", "按 bps 滑点必须填写大于 0 的数值");
  }

  const first = Object.values(fieldErrors)[0] ?? null;
  formError.value = first;
  return first === null;
}

function buildPayload(): CostProfileCreatePayload {
  const payload: CostProfileCreatePayload = {
    effective_from: form.effective_from.trim(),
    exchange: form.exchange.trim(),
    commission_mode: form.commission_mode,
    margin_exchange_rate: form.margin_exchange_rate.trim(),
    source: form.source,
    slippage_mode: form.slippage_mode,
    slippage_value: form.slippage_mode === "NONE" ? "0" : form.slippage_value.trim(),
  };
  for (const field of NON_NEGATIVE_FIELDS) {
    const value = form[field.key].trim();
    if (value !== "") payload[field.key] = value;
  }
  if (form.note.trim() !== "") payload.note = form.note.trim();
  return payload;
}

async function reloadSymbol(symbol: string) {
  try {
    const res = await costProfilesApi.versions(symbol);
    const next = rows.value.filter((row) => row.symbol !== symbol);
    if (res.versions.length > 0) {
      next.push({
        symbol,
        name: _nameBySymbol[symbol] || null,
        exchange: res.versions[0].exchange || exchangeFor(symbol),
        versions: res.versions,
      });
      next.sort((a, b) => a.symbol.localeCompare(b.symbol));
    }
    rows.value = next;
    updateCachedSymbol(symbol, res.versions);
    updateMissingWarning();
  } catch (e) {
    partialWarning.value = `版本已保存，但刷新 ${symbol} 失败：${errorText(e)}；请点击“重试”。`;
  }
}

async function submit() {
  // F-107：按钮 disabled 之外还要 in-flight guard + 提交前复核。
  if (saving.value) return;
  formError.value = null;
  if (!validateForm()) return;
  const symbol = form.symbol.trim();
  saving.value = true;
  try {
    await costProfilesApi.create(symbol, buildPayload());
    showCreate.value = false;
    message.success(`${symbol} 已新增成本版本`);
    await reloadSymbol(symbol);
  } catch (e) {
    formError.value = errorText(e);
  } finally {
    saving.value = false;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <div class="costs-page">
    <div class="page-head">
      <div>
        <div class="page-title">成本配置</div>
        <div class="page-sub">品种级费率版本 · 回测与实盘同源 · 未配置 fail-closed</div>
      </div>
      <n-space align="center">
        <span v-if="rows.length > 0" class="dim num">已配置 {{ rows.length }} 个品种</span>
        <n-button size="small" :loading="loading" data-testid="cost-refresh" @click="load(true)">
          刷新
        </n-button>
        <n-button
          v-if="isAdmin"
          size="small"
          type="primary"
          data-testid="cost-add"
          @click="openCreate()"
        >
          新增版本
        </n-button>
      </n-space>
    </div>

    <div class="cost-summary" data-testid="cost-summary">
      <span class="summary-item summary-success" data-testid="cost-summary-calibrated">
        已校准 <b class="num">{{ summary.calibrated }}</b>
      </span>
      <span class="summary-item summary-warn" data-testid="cost-summary-baseline">
        基准未校准 <b class="num">{{ summary.baseline }}</b>
      </span>
      <span class="summary-item" data-testid="cost-summary-missing">
        未配置 <b class="num">{{ summary.missing }}</b>
      </span>
      <span
        class="summary-item"
        :class="{ 'summary-warn': summary.failed > 0 }"
        data-testid="cost-summary-failed"
      >
        部分失败 <b class="num">{{ summary.failed }}</b>
      </span>
    </div>

    <div class="cost-toolbar">
      <n-input
        v-model:value="search"
        size="small"
        clearable
        placeholder="搜索品种 / 名称 / 交易所"
        class="search-input"
        data-testid="cost-search"
      />
      <n-checkbox v-model:checked="onlyMissing" data-testid="cost-only-missing">
        仅看未配置
      </n-checkbox>
      <span class="dim num">显示 {{ visibleConfigured.length + visibleMissing.length }} / {{ totalItems }}</span>
    </div>

    <n-alert type="info" :bordered="false" class="page-alert" data-testid="cost-default-policy">
      默认口径：交易所标准 + 0.01 元/手（按成交额模式先算成交额再加 0.01 元/手）、
      保证金按交易所标准（券商加收留空）、滑点 0。EXCHANGE_DEFAULT 是系统基准值，
      仍需按交易所公告/结算单校准。
    </n-alert>

    <n-alert
      v-if="!isAdmin"
      type="info"
      :bordered="false"
      class="page-alert"
      data-testid="cost-readonly-hint"
    >
      当前为只读：仅管理员可新增成本版本。
    </n-alert>

    <n-alert v-if="error" type="error" class="page-alert" data-testid="cost-error">
      <div class="alert-row">
        <span>{{ error }}</span>
        <n-button size="tiny" tertiary data-testid="cost-retry" @click="load(true)">重试</n-button>
      </div>
      <div v-if="rows.length > 0" class="dim" style="margin-top: 6px">
        下方为上次成功加载的数据，可能已过期。
      </div>
    </n-alert>

    <n-alert
      v-if="partialWarning"
      type="warning"
      class="page-alert"
      data-testid="cost-partial-warning"
    >
      <div class="alert-row">
        <span>{{ partialWarning }}</span>
        <n-button size="tiny" tertiary data-testid="cost-partial-retry" @click="load(true)">
          重试
        </n-button>
      </div>
    </n-alert>

    <div v-if="loading && rows.length === 0" class="cost-list" data-testid="cost-skeleton">
      <n-card v-for="i in 3" :key="i" size="small" class="cost-card">
        <n-skeleton text style="width: 28%" />
        <n-skeleton text :repeat="2" style="margin-top: 12px" />
      </n-card>
    </div>

    <n-empty
      v-else-if="!error && rows.length === 0"
      description="还没有任何品种的成本配置"
      data-testid="cost-empty"
    >
      <template #extra>
        <span class="empty-hint">
          未配置品种在回测/实盘会 fail-closed，不会使用近似默认值；
          {{ isAdmin ? "管理员可点击“新增版本”补录。" : "请联系管理员补录。" }}
        </span>
      </template>
    </n-empty>

    <div v-else-if="!hasVisible" class="filter-empty" data-testid="cost-filter-empty">
      没有匹配的品种{{ onlyMissing ? "（当前筛选：仅看未配置）" : "" }}
    </div>

    <div v-else class="cost-list">
      <n-card
        v-for="row in visibleConfigured"
        :key="`row-${row.symbol}`"
        size="small"
        class="cost-card"
        data-testid="cost-row"
        :data-symbol="row.symbol"
      >
        <div class="cost-head">
          <div class="cost-identity">
            <span class="cost-symbol num">{{ row.symbol }}</span>
            <span v-if="row.name" class="cost-name">{{ row.name }}</span>
            <span class="dim exchange-tag">{{ row.exchange }}</span>
            <n-tag size="small" :bordered="false" type="default">
              v{{ row.versions[0].version }}
            </n-tag>
            <span
              class="source-pill"
              :class="calibrationTone(row.versions[0].source)"
              :title="sourceText(row.versions[0].source)"
              data-testid="cost-source-tag"
            >
              {{ calibrationText(row.versions[0].source) }}
            </span>
            <n-tag size="small" :bordered="false" type="info">
              {{ modeText(row.versions[0].commission_mode) }}
            </n-tag>
          </div>
          <n-space align="center" :size="8">
            <span class="dim num">生效 {{ row.versions[0].effective_from }}</span>
            <n-button
              size="tiny"
              quaternary
              data-testid="cost-history-toggle"
              @click="toggleHistory(row.symbol)"
            >
              历史 {{ row.versions.length }}
            </n-button>
            <n-button
              v-if="isAdmin"
              size="tiny"
              tertiary
              data-testid="cost-add-symbol"
              @click="openCreate(row.symbol)"
            >
              新增版本
            </n-button>
          </n-space>
        </div>

        <div
          v-if="row.versions[0].source === 'EXCHANGE_DEFAULT'"
          class="cost-default-strip"
          data-testid="cost-ex-default"
        >
          EXCHANGE_DEFAULT 基准：交易所标准 + 0.01 元/手、保证金交易所、滑点 0；
          请按交易所公告/结算单校准后再用于实盘。
        </div>

        <div class="cost-grid">
          <div v-for="bucket in FEE_BUCKETS" :key="bucket.key" class="num">
            <span class="label">{{ bucket.label }}</span>
            <span
              :class="{ 'bucket-missing': bucketCell(row.versions[0], bucket.key).missing }"
            >{{ bucketCell(row.versions[0], bucket.key).text }}</span>
          </div>
          <div class="num">
            <span class="label">保证金</span>{{ marginText(row.versions[0]) }}
          </div>
          <div class="num">
            <span class="label">滑点</span>{{ slippageText(row.versions[0]) }}
          </div>
          <div class="num">
            <span class="label">每手加收</span>{{ brokerFeeText(row.versions[0].broker_per_lot_fee) }}
          </div>
        </div>

        <div class="cost-note" :title="row.versions[0].note ?? ''">
          <span class="label">说明</span>{{ noteText(row.versions[0].note) }}
        </div>

        <div v-if="expanded === row.symbol" class="cost-history" data-testid="cost-history">
          <table class="cost-table">
            <thead>
              <tr>
                <th>版本</th>
                <th>生效日</th>
                <th>来源</th>
                <th>手续费模式</th>
                <th>开仓</th>
                <th>保证金</th>
                <th>滑点</th>
                <th>创建人</th>
                <th>创建时间</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="version in row.versions" :key="version.effective_from">
                <td class="num">v{{ version.version }}</td>
                <td class="num">{{ version.effective_from }}</td>
                <td>
                  {{ sourceText(version.source) }}
                  <span class="dim">· {{ calibrationText(version.source) }}</span>
                </td>
                <td>{{ modeText(version.commission_mode) }}</td>
                <td
                  class="num"
                  :class="{ 'bucket-missing': bucketCell(version, 'open').missing }"
                >
                  {{ bucketCell(version, "open").text }}
                </td>
                <td class="num">{{ marginText(version) }}</td>
                <td class="num">{{ slippageText(version) }}</td>
                <td>{{ version.created_by ?? "--" }}</td>
                <td class="num">{{ localReceiveTime(version.created_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </n-card>

      <n-card
        v-for="item in visibleMissing"
        :key="`missing-${item.symbol}`"
        size="small"
        class="cost-card cost-card-missing"
        data-testid="cost-row-missing"
        :data-symbol="item.symbol"
      >
        <div class="cost-head">
          <div class="cost-identity">
            <span class="cost-symbol num">{{ item.symbol }}</span>
            <span v-if="item.name" class="cost-name">{{ item.name }}</span>
            <span class="dim exchange-tag">{{ item.exchange }}</span>
            <span class="source-pill source-warn">未配置（fail-closed）</span>
          </div>
          <n-button
            v-if="isAdmin"
            size="tiny"
            tertiary
            data-testid="cost-add-missing"
            @click="openCreate(item.symbol)"
          >
            补录
          </n-button>
        </div>
      </n-card>

      <div v-if="hasMore" class="load-more">
        <n-button size="small" data-testid="cost-load-more" @click="loadMore">
          加载更多（还有 {{ totalItems - renderCount }} 个）
        </n-button>
      </div>
    </div>

    <n-modal
      v-model:show="showCreate"
      preset="card"
      title="新增成本版本"
      :style="{ width: 'var(--modal-w-lg)', maxWidth: 'var(--modal-viewport-cap)' }"
      :content-style="{ maxHeight: 'calc(100vh - 220px)', overflowY: 'auto' }"
      :mask-closable="false"
      :close-on-esc="!saving"
      :closable="!saving"
      data-testid="cost-create-modal"
    >
      <n-alert type="info" :bordered="false" class="form-alert" data-testid="cost-form-default">
        默认口径：交易所标准 + 0.01 元/手、保证金交易所标准（券商加收留空）、滑点 0。
        新版本生效日必须晚于该品种现有最新版本。
      </n-alert>
      <n-alert
        v-if="formError"
        type="error"
        class="form-alert"
        data-testid="cost-form-error"
      >
        {{ formError }}
      </n-alert>

      <n-form class="cost-form" label-placement="top">
        <div class="form-section-title">品种与生效日</div>
        <n-form-item
          label="品种"
          required
          :validation-status="status('symbol')"
          :feedback="feedback('symbol')"
        >
          <n-select
            :value="form.symbol || null"
            :options="symbolOptions"
            filterable
            placeholder="搜索并选择品种"
            data-testid="cost-symbol"
            @update:value="onSymbolChange"
          />
        </n-form-item>
        <n-form-item
          label="生效日"
          required
          :validation-status="status('effective_from')"
          :feedback="feedback('effective_from')"
        >
          <n-date-picker
            :formatted-value="form.effective_from || null"
            type="date"
            value-format="yyyy-MM-dd"
            placeholder="选择生效日（须晚于最新版本日）"
            :is-date-disabled="isDateDisabled"
            style="width: 100%"
            data-testid="cost-effective-from"
            @update:formatted-value="onEffectiveFromChange"
          />
        </n-form-item>
        <n-form-item
          label="交易所（随品种自动带出）"
          required
          :validation-status="status('exchange')"
          :feedback="feedback('exchange')"
        >
          <n-input
            :value="form.exchange"
            disabled
            placeholder="选择品种后自动带出"
            data-testid="cost-exchange"
          />
        </n-form-item>
        <n-form-item label="手续费模式" required>
          <n-select
            :value="form.commission_mode"
            :options="modeOptions"
            data-testid="cost-commission-mode"
            @update:value="onModeChange"
          />
        </n-form-item>
        <n-form-item label="费率来源" required>
          <n-select
            v-model:value="form.source"
            :options="sourceOptions"
            data-testid="cost-source"
          />
        </n-form-item>

        <div class="form-section-title">手续费</div>
        <n-form-item
          label="开仓每手费（元/手）"
          :validation-status="status('open_per_lot')"
          :feedback="feedback('open_per_lot')"
        >
          <n-input
            v-if="form.commission_mode !== 'BY_NOTIONAL'"
            v-model:value="form.open_per_lot"
            data-testid="cost-open-per-lot"
          />
          <span v-else class="field-off">按成交额模式不使用</span>
        </n-form-item>
        <n-form-item
          label="开仓费率（成交额比例，0.0001 = 0.01%）"
          :validation-status="status('open_rate')"
          :feedback="feedback('open_rate')"
        >
          <n-input
            v-if="form.commission_mode !== 'PER_LOT'"
            v-model:value="form.open_rate"
            data-testid="cost-open-rate"
          />
          <span v-else class="field-off">按手模式不使用</span>
        </n-form-item>
        <n-form-item
          label="平仓每手费（元/手）"
          :validation-status="status('close_per_lot')"
          :feedback="feedback('close_per_lot')"
        >
          <n-input
            v-if="form.commission_mode !== 'BY_NOTIONAL'"
            v-model:value="form.close_per_lot"
            data-testid="cost-close-per-lot"
          />
          <span v-else class="field-off">按成交额模式不使用</span>
        </n-form-item>
        <n-form-item
          label="平仓费率（成交额比例）"
          :validation-status="status('close_rate')"
          :feedback="feedback('close_rate')"
        >
          <n-input
            v-if="form.commission_mode !== 'PER_LOT'"
            v-model:value="form.close_rate"
            data-testid="cost-close-rate"
          />
          <span v-else class="field-off">按手模式不使用</span>
        </n-form-item>
        <n-form-item
          label="平今每手费（元/手）"
          :validation-status="status('close_today_per_lot')"
          :feedback="feedback('close_today_per_lot')"
        >
          <n-input
            v-if="form.commission_mode !== 'BY_NOTIONAL'"
            v-model:value="form.close_today_per_lot"
            placeholder="留空 = 该桶未配置（fail-closed）"
            data-testid="cost-close-today-per-lot"
          />
          <span v-else class="field-off">按成交额模式不使用</span>
        </n-form-item>
        <n-form-item
          label="平今费率（成交额比例）"
          :validation-status="status('close_today_rate')"
          :feedback="feedback('close_today_rate')"
        >
          <n-input
            v-if="form.commission_mode !== 'PER_LOT'"
            v-model:value="form.close_today_rate"
            placeholder="留空 = 该桶未配置（fail-closed）"
            data-testid="cost-close-today-rate"
          />
          <span v-else class="field-off">按手模式不使用</span>
        </n-form-item>
        <n-form-item
          label="平昨每手费（元/手）"
          :validation-status="status('close_yesterday_per_lot')"
          :feedback="feedback('close_yesterday_per_lot')"
        >
          <n-input
            v-if="form.commission_mode !== 'BY_NOTIONAL'"
            v-model:value="form.close_yesterday_per_lot"
            placeholder="留空 = 该桶未配置（fail-closed）"
            data-testid="cost-close-yesterday-per-lot"
          />
          <span v-else class="field-off">按成交额模式不使用</span>
        </n-form-item>
        <n-form-item
          label="平昨费率（成交额比例）"
          :validation-status="status('close_yesterday_rate')"
          :feedback="feedback('close_yesterday_rate')"
        >
          <n-input
            v-if="form.commission_mode !== 'PER_LOT'"
            v-model:value="form.close_yesterday_rate"
            placeholder="留空 = 该桶未配置（fail-closed）"
            data-testid="cost-close-yesterday-rate"
          />
          <span v-else class="field-off">按手模式不使用</span>
        </n-form-item>
        <n-form-item
          label="券商每手加收（元/手）"
          :validation-status="status('broker_per_lot_fee')"
          :feedback="feedback('broker_per_lot_fee')"
        >
          <n-input v-model:value="form.broker_per_lot_fee" data-testid="cost-broker-per-lot-fee" />
        </n-form-item>
        <n-form-item
          label="券商按额加收（比例）"
          :validation-status="status('broker_rate')"
          :feedback="feedback('broker_rate')"
        >
          <n-input
            v-model:value="form.broker_rate"
            placeholder="留空 = 0"
            data-testid="cost-broker-rate"
          />
        </n-form-item>
        <n-form-item
          label="单笔最低手续费（元）"
          :validation-status="status('min_commission_per_order')"
          :feedback="feedback('min_commission_per_order')"
        >
          <n-input
            v-model:value="form.min_commission_per_order"
            placeholder="留空 = 0"
            data-testid="cost-min-commission"
          />
        </n-form-item>

        <div class="form-section-title">保证金与滑点</div>
        <n-form-item
          label="交易所保证金率（比例 0-1）"
          required
          :validation-status="status('margin_exchange_rate')"
          :feedback="feedback('margin_exchange_rate')"
        >
          <n-input
            v-model:value="form.margin_exchange_rate"
            placeholder="如 0.12 = 12%"
            data-testid="cost-margin-exchange-rate"
          />
        </n-form-item>
        <n-form-item
          label="券商保证金率（比例 0-1）"
          :validation-status="status('margin_broker_rate')"
          :feedback="feedback('margin_broker_rate')"
        >
          <n-input
            v-model:value="form.margin_broker_rate"
            placeholder="留空 = 不加收"
            data-testid="cost-margin-broker-rate"
          />
        </n-form-item>
        <n-form-item
          label="节假日保证金率（比例 0-1）"
          :validation-status="status('margin_holiday_rate')"
          :feedback="feedback('margin_holiday_rate')"
        >
          <n-input
            v-model:value="form.margin_holiday_rate"
            placeholder="留空 = 按交易所普通日"
            data-testid="cost-margin-holiday-rate"
          />
        </n-form-item>
        <n-form-item
          label="节假日保证金倍数"
          :validation-status="status('margin_holiday_multiplier')"
          :feedback="feedback('margin_holiday_multiplier')"
        >
          <n-input
            v-model:value="form.margin_holiday_multiplier"
            placeholder="留空 = 1"
            data-testid="cost-margin-holiday-multiplier"
          />
        </n-form-item>
        <n-form-item
          label="滑点模式"
          :validation-status="status('slippage_value')"
          :feedback="feedback('slippage_value')"
        >
          <n-select
            :value="form.slippage_mode"
            :options="slippageOptions"
            data-testid="cost-slippage-mode"
            @update:value="onSlippageModeChange"
          />
        </n-form-item>
        <n-form-item label="滑点数值">
          <n-input
            v-model:value="form.slippage_value"
            :disabled="form.slippage_mode === 'NONE'"
            data-testid="cost-slippage-value"
          />
        </n-form-item>

        <div class="form-section-title">备注</div>
        <n-form-item label="说明（来源公告/校准依据）">
          <n-input
            v-model:value="form.note"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 4 }"
            placeholder="记录费率来源、公告链接或待校准项；不写 JSON"
            data-testid="cost-note"
          />
        </n-form-item>
      </n-form>

      <template #footer>
        <n-space justify="end">
          <n-button :disabled="saving" data-testid="cost-cancel" @click="closeCreate">
            取消
          </n-button>
          <n-button
            type="primary"
            :loading="saving"
            data-testid="cost-submit"
            @click="submit"
          >
            保存新版本
          </n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.costs-page {
  padding: 4px 0 24px;
}
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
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
  margin-bottom: var(--page-gap);
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.dim {
  color: var(--text-tertiary);
}
.empty-hint {
  display: block;
  max-width: 520px;
  font-size: 12px;
  color: var(--text-tertiary);
  line-height: 1.6;
}
.cost-summary {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 20px;
  margin-bottom: 10px;
  padding: 8px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
  font-size: 12px;
  color: var(--text-secondary);
}
.summary-item b {
  margin-left: 4px;
  color: var(--text-primary);
  font-weight: 600;
}
.summary-success b {
  color: var(--success);
}
.summary-warn b {
  color: var(--warn);
}
.cost-toolbar {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: var(--page-gap);
}
.search-input {
  max-width: 240px;
}
.cost-list {
  display: flex;
  flex-direction: column;
  gap: var(--page-gap);
}
.cost-card {
  background: var(--bg-surface);
}
.cost-card-missing {
  border: 1px dashed var(--warn);
}
.cost-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.cost-identity {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.cost-symbol {
  font-size: 16px;
  font-weight: 600;
  letter-spacing: 0.3px;
}
.cost-name {
  font-size: 12px;
  color: var(--text-secondary);
}
.exchange-tag {
  font-size: 12px;
}
.source-pill {
  display: inline-block;
  padding: 0 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  font-size: 12px;
  line-height: 20px;
  color: var(--text-secondary);
}
.source-warn {
  border-color: var(--warn);
  color: var(--warn);
}
.source-success {
  border-color: var(--success);
  color: var(--success);
}
.source-info {
  border-color: var(--accent);
  color: var(--accent);
}
.source-neutral {
  border-color: var(--border-strong);
  color: var(--text-secondary);
}
.cost-default-strip {
  margin-top: 10px;
  padding: 6px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--warn);
  color: var(--text-primary);
  font-size: 12px;
  line-height: 1.5;
}
.cost-grid {
  margin-top: 10px;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 8px 16px;
  font-size: 13px;
}
.cost-grid .label,
.cost-note .label {
  display: inline-block;
  min-width: 64px;
  margin-right: 6px;
  color: var(--text-tertiary);
  font-size: 12px;
}
.bucket-missing {
  color: var(--warn);
}
.cost-note {
  margin-top: 8px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.cost-history {
  margin-top: 12px;
  border-top: 1px dashed var(--border);
  padding-top: 10px;
  overflow-x: auto;
}
.cost-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.cost-table th,
.cost-table td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  white-space: nowrap;
}
.cost-table th {
  color: var(--text-tertiary);
  font-weight: 500;
}
.filter-empty {
  padding: 24px;
  text-align: center;
  font-size: 13px;
  color: var(--text-tertiary);
  border: 1px dashed var(--border);
  border-radius: var(--radius-md);
}
.load-more {
  display: flex;
  justify-content: center;
  padding: 4px 0;
}
.form-alert {
  margin-bottom: 12px;
}
.cost-form {
  max-width: var(--modal-w-md);
}
.form-section-title {
  margin: 4px 0 8px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  border-left: 3px solid var(--accent);
  padding-left: 8px;
}
.field-off {
  display: block;
  padding: 7px 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
@media (max-width: 900px) {
  .page-head {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>
