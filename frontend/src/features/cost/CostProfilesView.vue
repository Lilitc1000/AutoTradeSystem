<script setup lang="ts">
/** 成本配置页（设计 §10/§13）：品种级费率版本（仅管理员可用）。
 *
 *  关键约束：
 *  - 路由守卫已限制仅 admin 可进；页面内的 `isAdmin` 条件只作防御性兜底。
 *  - 数据来源：`/api/market/instruments` 提供品种范围（含交易所），逐品种取
 *    `GET /api/cost-profiles/{symbol}/versions`（新→旧，[0] 即当前版本）。
 *    未配置品种是合法状态（fail-closed），不伪造默认行；
 *  - 新增版本只允许 admin；表单/校验在 `CostProfileFormModal`，API 仍在本页；
 *    后端仍做最终校验（409 重叠、422 不完整）；
 *  - 错误文案走 `errorText`，页面不得直出 `{detail:{code,...}}` 原始 JSON；
 *  - 版本请求按品种并发（限 6），sessionStorage 缓存 60s，刷新用序号丢弃旧响应；
 *    写成功后只刷新该品种；列表分批渲染，避免 86 品种一次全量挂载。
 */
import { computed, onMounted, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NEmpty,
  NInput,
  NSkeleton,
  NSpace,
  useMessage,
} from "naive-ui";
import {
  costProfilesApi,
  type CostProfileCreatePayload,
  type CostProfileVersionView,
} from "../../api/cost_profiles";
import { marketApi } from "../../api/market";
import { errorText } from "../../lib/errors";
import { useAuthStore } from "../../stores/auth";
import CostProfileCard from "./components/CostProfileCard.vue";
import CostProfileFormModal from "./components/CostProfileFormModal.vue";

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
const formSymbol = ref("");
const formKey = ref(0);
const search = ref("");
const onlyMissing = ref(false);
const renderCount = ref(24);

let _loadSeq = 0;
let _nameBySymbol: Record<string, string> = {};
let _exchangeBySymbol: Record<string, string> = {};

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
      ? `另有 ${count} 个品种尚未配置成本版本（回测/实盘将阻断），管理员可补录。`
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
  formSymbol.value = symbol;
  formKey.value += 1;
  showCreate.value = true;
}

function onFormShowChange(value: boolean) {
  showCreate.value = value;
}

/** 子组件校验通过后提交：API 调用留在页面，失败文案在弹窗内渲染。 */
async function submit(payload: CostProfileCreatePayload, symbol: string) {
  // F-107：按钮 disabled 之外还要 in-flight guard + 提交前复核。
  if (saving.value) return;
  formError.value = null;
  saving.value = true;
  try {
    await costProfilesApi.create(symbol, payload);
    showCreate.value = false;
    message.success(`${symbol} 已新增成本版本`);
    await reloadSymbol(symbol);
  } catch (e) {
    formError.value = errorText(e);
  } finally {
    saving.value = false;
  }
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
    partialWarning.value = `版本已保存，但刷新 ${symbol} 失败：${errorText(e)}；请点击「重试」。`;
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
        <div class="page-sub">品种级费率版本 · 回测与实盘同源 · 未配置则阻断</div>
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
      保证金按交易所标准（券商加收留空）、滑点 0。交易所基准值仅作系统默认参考，
      仍需按交易所公告/结算单校准。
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
          未配置品种在回测/实盘中会被阻断，不会使用近似默认值；
          {{ isAdmin ? "管理员可点击「新增版本」补录。" : "请联系管理员补录。" }}
        </span>
      </template>
    </n-empty>

    <div v-else-if="!hasVisible" class="filter-empty" data-testid="cost-filter-empty">
      没有匹配的品种{{ onlyMissing ? "（当前筛选：仅看未配置）" : "" }}
    </div>

    <div v-else class="cost-list">
      <CostProfileCard
        v-for="row in visibleConfigured"
        :key="`row-${row.symbol}`"
        :symbol="row.symbol"
        :name="row.name"
        :exchange="row.exchange"
        :versions="row.versions"
        :expanded="expanded === row.symbol"
        :is-admin="isAdmin"
        @toggle-history="toggleHistory(row.symbol)"
        @add-symbol="openCreate(row.symbol)"
      />

      <CostProfileCard
        v-for="item in visibleMissing"
        :key="`missing-${item.symbol}`"
        :symbol="item.symbol"
        :name="item.name"
        :exchange="item.exchange"
        :versions="null"
        :expanded="false"
        :is-admin="isAdmin"
        @add-missing="openCreate(item.symbol)"
      />

      <div v-if="hasMore" class="load-more">
        <n-button size="small" data-testid="cost-load-more" @click="loadMore">
          加载更多（还有 {{ totalItems - renderCount }} 个）
        </n-button>
      </div>
    </div>

    <CostProfileFormModal
      :show="showCreate"
      :initial-symbol="formSymbol"
      :open-key="formKey"
      :symbol-options="symbolOptions"
      :latest-effective-from="latestEffectiveFrom"
      :exchange-for="exchangeFor"
      :server-error="formError"
      :saving="saving"
      @update:show="onFormShowChange"
      @submit="submit"
    />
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
  gap: 6px 12px;
  margin-bottom: 10px;
  padding: 8px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
  font-size: 12px;
  color: var(--text-secondary);
}
/* 四项统计之间加竖线分隔，避免「0 基准未校准 21」被连读；760 下仍同一行可读。 */
.summary-item + .summary-item::before {
  content: "";
  display: inline-block;
  width: 1px;
  height: 10px;
  margin-right: 12px;
  background: var(--border-strong);
  vertical-align: middle;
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
@media (max-width: 900px) {
  .page-head {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>
