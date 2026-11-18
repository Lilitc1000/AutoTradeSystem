<script lang="ts">
/** 行情列表缓存（模块作用域，跨组件挂载复用）。
 *
 * 背景：从品种详情返回列表时组件重新挂载。若缓存随组件销毁，86 张卡片模型与
 * sparkline 都要从零重建，返回瞬间会卡一下。这里把缓存放在模块级：
 *  - tickSeries 由 store 保留（离开列表 60s 内不清）；
 *  - 卡片模型 / sparkline 引用缓存由本模块持有，重新挂载直接命中，
 *    未变化卡片的 SVG path 不会重算；
 *  - 卸载后 60s 内仍无人回到列表则释放，避免缓存常驻内存。
 */
import {
  clearMarketListCaches,
  createMarketListCaches,
  MARKET_LIST_CACHE_IDLE_MS,
} from "../lib/market_list_cache";

/** sparkline 独立刷新周期：价格文本随 250ms 批量窗口更新，走势降频到 1s，
 *  避免 86 条 SVG path 每秒重算多次。 */
const SPARK_REFRESH_MS = 1_000;

const _listCaches = createMarketListCaches();
let _listCacheIdleTimer: number | null = null;

function _cancelListCacheIdleCleanup(): void {
  if (_listCacheIdleTimer !== null) {
    window.clearTimeout(_listCacheIdleTimer);
    _listCacheIdleTimer = null;
  }
}

function _scheduleListCacheIdleCleanup(): void {
  _cancelListCacheIdleCleanup();
  _listCacheIdleTimer = window.setTimeout(() => {
    _listCacheIdleTimer = null;
    clearMarketListCaches(_listCaches);
  }, MARKET_LIST_CACHE_IDLE_MS);
}
</script>

<script setup lang="ts">
/** 行情中心列表（P1）：全部主力合约 + 搜索 + 走势预览，点击进详情页。 */
import { computed, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import { useRouter } from "vue-router";
import { NAlert, NButton, NInput, NSkeleton, NTag } from "naive-ui";
import { useMarketStore } from "../stores/market";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import Sparkline from "../components/Sparkline.vue";
import QuoteSourceBadge from "../components/QuoteSourceBadge.vue";
import { changeClass, fmt, fmtPct } from "../lib/order";
import type { ListSparkline } from "../lib/list_sparkline";
import {
  buildMarketCards,
  buildSparkMap,
  pruneMarketListCaches,
  type MarketCardModel,
} from "../lib/market_list_cache";
import { CATEGORY_ORDER, categoryOf, type Category } from "../lib/product_categories";

const market = useMarketStore();
const tradeAccounts = useTradeAccountsStore();
const router = useRouter();
const keyword = ref("");

let _quotePoll: number | null = null;

/** 列表页实时订阅：只订阅单频道 `md.quotes.batch`（后端汇总全品种），SSE 连接数恒为 1。
 *  store 按 250ms 合并批量帧并跳过内容未变化的品种；5s 批量 REST 轮询仍保留作断线兜底。 */
function subscribeQuotes() {
  market.watchQuotes(market.instruments.map((item) => item.symbol));
}

/** 批量刷新行情快照（兜底）：一次请求覆盖全部品种（读 Redis 快照，开销极小）。 */
function pollQuotes() {
  const syms = market.instruments.map((i) => i.symbol);
  if (syms.length > 0) void market.loadQuotes(syms);
}

/** 首次加载/重试：拉快照并建批量行情订阅。 */
function refreshList() {
  pollQuotes();
  subscribeQuotes();
}

/** 账号切换：store 已关闭并按新账号重建批量订阅（_resetForAccountChange），
 *  页面只补一次快照，避免重复建连。旧账号在途响应由 store epoch 丢弃。 */
watch(() => tradeAccounts.activeId, pollQuotes);

/** 列表 sparkline 数据：历史 today_closes + 实时 tickSeries 合并（纯函数 + 按品种缓存）。
 *  ⚠️ 不得再直接读 item.today_closes——那是 5m 静态快照，盘中不会随 tick 更新。
 *
 *  这里刻意用 shallowRef + 手动刷新，而不是 computed 读 tickSeries：
 *  tickSeries 每个 tick 都 push，computed 会被 86 条路径重算拖住。走势按 1s
 *  统一起伏一次即可，价格文本仍随 store 的 250ms 批量窗口即时更新。 */
const sparkData = shallowRef<Record<string, ListSparkline>>({});
let _sparkTimer: number | null = null;
/** 当前活动的列表实例（模块级缓存只允许一个实例刷新，避免多实例/测试互相覆盖）。 */
const _viewToken = {};
let _activeView: object | null = null;

function refreshSparks() {
  if (_activeView !== _viewToken) return;
  sparkData.value = buildSparkMap(market.instruments, market.rawTickSeries(), _listCaches);
}

/** 品种列表加载/刷新后立即重建走势（首屏不等 1s）；tick 只由定时器驱动。 */
watch(() => market.instruments, refreshSparks);

/** 品种展示模型（价格/涨幅/颜色/走势）按输入引用缓存：
 *  高频 tick 时只重建「快照或走势变化」的那一个品种，未变化卡片复用原对象引用，
 *  模板 `v-memo` 直接跳过整张卡片。 */
const cards = computed<MarketCardModel[]>(() => {
  const list = buildMarketCards(market.instruments, market.quotes, sparkData.value, _listCaches);
  // 品种列表刷新后清掉已下线品种，避免缓存随重试无限增长。
  if (_listCaches.cards.size !== list.length) {
    pruneMarketListCaches(_listCaches, market.instruments.map((item) => item.symbol));
  }
  return list;
});

/** 首次加载（还没有任何品种）才允许骨架占位；已有品种时刷新绝不再遮挡/禁用列表。 */
const firstLoading = computed(() => market.loading && market.instruments.length === 0);

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase();
  if (!kw) return cards.value;
  return cards.value.filter(
    (m) =>
      m.item.symbol.toLowerCase().includes(kw) || m.item.name.includes(keyword.value.trim()),
  );
});

interface MarketGroup {
  name: Category;
  items: MarketCardModel[];
}

/** 分组缓存签名：卡片模型引用逐项未变就复用上次分组，避免每 tick 重建全部组。 */
let _groupsCache: MarketGroup[] | null = null;
let _groupsSignature: MarketCardModel[] | null = null;

function _sameCards(a: readonly MarketCardModel[], b: readonly MarketCardModel[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return false;
  return true;
}

/** 按板块分组（组序固定，组内保持原有排序；空组不显示）。 */
const groups = computed<MarketGroup[]>(() => {
  const visible = filtered.value;
  if (
    _groupsCache !== null &&
    _groupsSignature !== null &&
    _sameCards(_groupsSignature, visible)
  ) {
    return _groupsCache;
  }
  const map = new Map<Category, MarketCardModel[]>();
  for (const model of visible) {
    const c = categoryOf(model.item.symbol);
    if (!map.has(c)) map.set(c, []);
    map.get(c)!.push(model);
  }
  const out = CATEGORY_ORDER.filter((c) => map.has(c)).map((c) => ({
    name: c,
    items: map.get(c)!,
  }));
  _groupsCache = out;
  _groupsSignature = visible;
  return out;
});

/** U-10：结果计数随搜索联动（无搜索时展示全量）。 */
const countText = computed(() => {
  const total = market.instruments.length;
  if (!keyword.value.trim()) return `共 ${total} 个品种`;
  return `匹配 ${filtered.value.length} / 共 ${total} 个品种`;
});

function _open(symbol: string) {
  void router.push(`/market/${symbol}`);
}

/** 品种列表加载失败：区分「无品种」与「搜索无结果」，并提供重试。 */
const emptyNoInstruments = computed(
  () => !market.loading && !market.error && market.instruments.length === 0,
);
const emptyNoMatch = computed(
  () => !market.loading && market.instruments.length > 0 && filtered.value.length === 0,
);

async function retryInstruments() {
  await market.loadInstruments();
  if (!market.error) refreshList();
}

onMounted(() => {
  _activeView = _viewToken;
  // 返回列表：取消空闲清理，直接复用 tickSeries / 卡片模型 / sparkline 缓存。
  _cancelListCacheIdleCleanup();
  // 首屏立即用缓存/已有序列画出走势，不等 1s 节拍。
  refreshSparks();
  if (market.instruments.length === 0) {
    // 品种加载完立即拉快照 + 建批量行情订阅，别让首屏空等 5s
    void market.loadInstruments().then(refreshList);
  } else {
    refreshList();
  }
  _quotePoll = window.setInterval(pollQuotes, 5000);
  _sparkTimer = window.setInterval(refreshSparks, SPARK_REFRESH_MS);
});

onUnmounted(() => {
  if (_activeView === _viewToken) _activeView = null;
  // 切页关掉批量行情 SSE（否则持续占用 Redis pubsub/内存），但**保留** tickSeries：
  // 60s 内返回列表可直接复用，避免重建 86 条 sparkline；超时由 store 空闲清理。
  market.stopQuoteWatch();
  if (_quotePoll !== null) window.clearInterval(_quotePoll);
  if (_sparkTimer !== null) window.clearInterval(_sparkTimer);
  _sparkTimer = null;
  _scheduleListCacheIdleCleanup();
});
</script>

<template>
  <div class="market-page">
    <div class="market-toolbar">
      <n-input v-model:value="keyword" placeholder="搜索品种代码或名称，如 rb / 螺纹钢" clearable style="max-width: 360px" />
      <span class="text-tertiary" style="font-size: 12px" data-testid="market-count">
        {{ countText }} · 走势预览为当日分时；价格/涨幅取行情快照，已收盘显示最近行情，无行情显示 --
      </span>
    </div>

    <n-alert v-if="market.error" type="error" data-testid="market-error">
      <div class="market-error-row">
        <span>品种列表加载失败：{{ market.error }}</span>
        <n-button size="tiny" type="primary" tertiary data-testid="market-retry" @click="retryInstruments">
          重试
        </n-button>
      </div>
    </n-alert>

    <!-- 仅首次无数据用骨架；已有品种时任何刷新都不得遮罩列表（点击阻塞回归） -->
    <div
      v-if="firstLoading"
      class="market-grid"
      data-testid="market-loading"
      aria-busy="true"
    >
      <div
        v-for="n in 8"
        :key="n"
        class="market-skeleton-card"
        aria-hidden="true"
      >
        <n-skeleton height="16px" width="45%" />
        <n-skeleton height="11px" width="30%" style="margin-top: 6px" />
        <n-skeleton height="22px" width="55%" style="margin-top: 10px" />
        <n-skeleton height="32px" width="100%" style="margin-top: 10px" />
      </div>
    </div>
    <template v-else>
      <div v-for="g in groups" :key="g.name" class="market-group">
        <div class="market-group-head">
          <span class="mg-title">{{ g.name }}</span>
          <span class="text-tertiary" style="font-size: 12px">{{ g.items.length }} 个品种</span>
        </div>
        <div class="market-grid">
          <!-- v-memo：模型未变化的卡片整棵子树跳过 patch，高频 tick 只更新变化品种 -->
          <div
            v-for="model in g.items"
            :key="model.item.symbol"
            v-memo="[model]"
            class="market-card"
            data-testid="market-card"
            @click="_open(model.item.symbol)"
          >
            <div class="mc-head">
              <span class="mc-name">{{ model.item.name }}</span>
              <n-tag size="small" :bordered="false" type="info">{{ model.item.exchange }}</n-tag>
            </div>
            <div class="mc-symbol num text-tertiary">{{ model.item.symbol }}</div>
            <div class="mc-price num" :class="changeClass(model.pct)">
              {{ fmt(model.last) }}
              <span class="mc-pct">{{ fmtPct(model.pct) }}</span>
            </div>
            <div class="mc-source">
              <QuoteSourceBadge :quote="model.quote" compact />
            </div>
            <div class="mc-spark">
              <Sparkline
                :values="model.spark?.values ?? []"
                :ts="model.spark?.ts"
                :symbol="model.item.symbol"
                :day-start="model.spark?.dayStart ?? null"
                :up="model.up"
              />
            </div>
          </div>
        </div>
      </div>
      <div
        v-if="emptyNoInstruments"
        class="market-empty text-tertiary"
        data-testid="market-empty"
      >
        <div class="market-empty-title">暂无可交易品种</div>
        <div class="market-empty-hint">请确认行情服务已启动，或稍后重新加载</div>
        <n-button size="small" data-testid="market-empty-retry" @click="retryInstruments">
          重新加载
        </n-button>
      </div>
      <div v-else-if="emptyNoMatch" class="market-empty text-tertiary" data-testid="market-no-match">
        <div class="market-empty-title">未找到匹配品种</div>
        <div class="market-empty-hint">试试品种代码（如 rb）或中文名称（如 螺纹钢）</div>
        <n-button size="small" data-testid="market-clear-search" @click="keyword = ''">
          清除搜索
        </n-button>
      </div>
    </template>
  </div>
</template>

<style scoped>
.market-page {
  display: flex;
  flex-direction: column;
  gap: var(--page-gap);
}
.market-toolbar {
  display: flex;
  align-items: center;
  gap: var(--page-gap);
}
.market-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.market-group {
  margin-bottom: 16px;
}
.market-group-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin: 0 0 8px 2px;
}
.mg-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.market-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(var(--card-grid-min), 1fr));
  gap: 12px;
}
.market-card,
.market-skeleton-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 14px;
}
.market-card {
  cursor: pointer;
  transition: var(--transition);
  /* 显式声明可交互：父级/全局若有 pointer-events:none（如加载遮罩残留）不得波及卡片 */
  pointer-events: auto;
}
/* hover 必须独立成块、放在 `.market-card` 之后：任何后置的通用卡片规则不得覆盖它 */
.market-card:hover {
  border-color: var(--accent);
  transform: translateY(-1px);
}
.market-card:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
/* 骨架卡只表示首次加载，不可交互；真实卡片任何时候都不设 pointer-events:none */
.market-skeleton-card {
  cursor: default;
  pointer-events: none;
}
.mc-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.mc-name {
  font-size: 14px;
  font-weight: 600;
}
.mc-symbol {
  font-size: 11px;
  margin: 2px 0 6px;
}
.mc-price {
  font-size: 18px;
  font-weight: 600;
}
.mc-pct {
  font-size: 12px;
  margin-left: 6px;
}
.mc-source {
  margin-top: 2px;
}
.mc-spark {
  margin-top: 8px;
}
.market-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--metric-gap);
  min-height: max(360px, calc(100vh - var(--topbar-h) - 140px));
  padding: 32px 16px;
  text-align: center;
  font-size: 13px;
  border: 1px dashed var(--border);
  border-radius: var(--radius-lg);
  background: var(--bg-surface);
}
.market-empty-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-secondary);
}
.market-empty-hint {
  font-size: 12px;
  color: var(--text-tertiary);
}
</style>
