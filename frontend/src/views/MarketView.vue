<script setup lang="ts">
/** 行情中心列表（P1）：全部主力合约 + 搜索 + 走势预览，点击进详情页。 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { NAlert, NButton, NInput, NSpin, NTag } from "naive-ui";
import { useMarketStore, type TickPoint } from "../stores/market";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import Sparkline from "../components/Sparkline.vue";
import QuoteSourceBadge from "../components/QuoteSourceBadge.vue";
import type { InstrumentItem } from "../api/market";
import { changeClass, fmt, fmtPct } from "../lib/order";
import { quoteChangePct, quoteDisplayLast } from "../lib/quote";
import { buildListSparkline, type ListSparkline } from "../lib/list_sparkline";
import { CATEGORY_ORDER, categoryOf, type Category } from "../lib/product_categories";

const market = useMarketStore();
const tradeAccounts = useTradeAccountsStore();
const router = useRouter();
const keyword = ref("");

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase();
  if (!kw) return market.instruments;
  return market.instruments.filter(
    (i) => i.symbol.toLowerCase().includes(kw) || i.name.includes(keyword.value.trim()),
  );
});

/** 按板块分组（组序固定，组内保持原有排序；空组不显示）。 */
const groups = computed<{ name: Category; items: typeof filtered.value }[]>(() => {
  const map = new Map<Category, typeof filtered.value>();
  for (const it of filtered.value) {
    const c = categoryOf(it.symbol);
    if (!map.has(c)) map.set(c, []);
    map.get(c)!.push(it);
  }
  return CATEGORY_ORDER.filter((c) => map.has(c)).map((c) => ({ name: c, items: map.get(c)! }));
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

/** 列表盘中价格：只认行情快照（F80：不可用/研究/静态日线一律 `--`）；已收盘保留最近价。
 *  ⚠️ 不得用日线收盘/history 冒充实时价或涨跌幅（INV-80-7/11）。 */
function liveLast(item: InstrumentItem): number | null {
  return quoteDisplayLast(market.quotes[item.symbol]);
}

/** 涨幅只按同源 pre_settlement 计算；缺失/不可用显示 `--`，不回退列表日线基准。 */
function livePct(item: InstrumentItem): number | null {
  return quoteChangePct(market.quotes[item.symbol]);
}

let _quotePoll: number | null = null;

/** 列表页实时订阅：每个品种的 md.tick 频道（store 按 20 频道/连接分块）。
 *  批量 REST 轮询仍保留作断线兜底——SSE 为主，5s 轮询只补漏。 */
function subscribeTicks() {
  market.watchQuotes(market.instruments.map((item) => item.symbol));
}

/** 批量刷新行情快照（兜底）：一次请求覆盖全部品种（读 Redis 快照，开销极小）。 */
function pollQuotes() {
  const syms = market.instruments.map((i) => i.symbol);
  if (syms.length > 0) void market.loadQuotes(syms);
}

/** 首次加载/重试：拉快照并建 tick 订阅。 */
function refreshList() {
  pollQuotes();
  subscribeTicks();
}

/** 账号切换：store 已关闭并按新账号重建批量订阅（_resetForAccountChange），
 *  页面只补一次快照，避免重复建连。旧账号在途响应由 store epoch 丢弃。 */
watch(() => tradeAccounts.activeId, pollQuotes);

/** 列表 sparkline 数据：历史 today_closes + 实时 tickSeries 合并（纯函数）。
 *  ⚠️ 不得再直接读 item.today_closes——那是 5m 静态快照，盘中不会随 tick 更新。
 *
 *  86 品种每秒都可能收到 tick；若任一 tick 都重算全部品种（每品种最多 600 点），
 *  会把主线程拖慢。这里按品种缓存，只重建「序列引用/长度/末点」变化的那个品种。 */
const EMPTY_TICKS: TickPoint[] = [];
interface SparkCacheEntry {
  item: InstrumentItem;
  ticks: TickPoint[];
  length: number;
  lastTs: number;
  lastPrice: number;
  value: ListSparkline;
}
const _sparkCache = new Map<string, SparkCacheEntry>();

const sparkData = computed<Record<string, ListSparkline>>(() => {
  const out: Record<string, ListSparkline> = {};
  for (const item of market.instruments) {
    const ticks = market.tickSeries[item.symbol] ?? EMPTY_TICKS;
    const tail = ticks.length > 0 ? ticks[ticks.length - 1] : null;
    const lastTs = tail?.ts ?? 0;
    const lastPrice = tail?.price ?? 0;
    const cached = _sparkCache.get(item.symbol);
    if (
      cached &&
      cached.item === item &&
      cached.ticks === ticks &&
      cached.length === ticks.length &&
      cached.lastTs === lastTs &&
      cached.lastPrice === lastPrice
    ) {
      out[item.symbol] = cached.value;
      continue;
    }
    const value = buildListSparkline({
      symbol: item.symbol,
      item,
      ticks,
    });
    _sparkCache.set(item.symbol, {
      item,
      ticks,
      length: ticks.length,
      lastTs,
      lastPrice,
      value,
    });
    out[item.symbol] = value;
  }
  return out;
});

/** sparkline 颜色与价格涨跌幅同源：实时快照涨→红、跌→绿、平/未知→灰。 */
function sparkUp(item: InstrumentItem): boolean | null {
  const pct = livePct(item);
  return pct === null || pct === 0 ? null : pct > 0;
}

onMounted(() => {
  if (market.instruments.length === 0) {
    // 品种加载完立即拉快照 + 建 tick 订阅，别让首屏空等 5s
    void market.loadInstruments().then(refreshList);
  } else {
    refreshList();
  }
  _quotePoll = window.setInterval(pollQuotes, 5000);
});

onUnmounted(() => {
  // 切页必须关掉 5 条批量 SSE 连接，否则会持续占用 Redis pubsub/内存；
  // 同时清空列表品种的实时序列（上限 TICK_SERIES_CAP 仅在订阅期间有效）。
  market.stopQuoteWatch({ clearSeries: true });
  if (_quotePoll !== null) window.clearInterval(_quotePoll);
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

    <n-spin :show="market.loading">
      <div v-for="g in groups" :key="g.name" class="market-group">
        <div class="market-group-head">
          <span class="mg-title">{{ g.name }}</span>
          <span class="text-tertiary" style="font-size: 12px">{{ g.items.length }} 个品种</span>
        </div>
        <div class="market-grid">
          <div v-for="item in g.items" :key="item.symbol" class="market-card" @click="_open(item.symbol)">
            <div class="mc-head">
              <span class="mc-name">{{ item.name }}</span>
              <n-tag size="small" :bordered="false" type="info">{{ item.exchange }}</n-tag>
            </div>
            <div class="mc-symbol num text-tertiary">{{ item.symbol }}</div>
            <div class="mc-price num" :class="changeClass(livePct(item))">
              {{ fmt(liveLast(item)) }}
              <span class="mc-pct">{{ fmtPct(livePct(item)) }}</span>
            </div>
            <div class="mc-source">
              <QuoteSourceBadge :quote="market.quotes[item.symbol] ?? null" compact />
            </div>
            <div class="mc-spark">
              <Sparkline
                :values="sparkData[item.symbol]?.values ?? []"
                :ts="sparkData[item.symbol]?.ts"
                :symbol="item.symbol"
                :day-start="sparkData[item.symbol]?.dayStart ?? null"
                :up="sparkUp(item)"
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
    </n-spin>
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
.market-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 14px;
  cursor: pointer;
  transition: var(--transition);
}
.market-card:hover {
  border-color: var(--accent);
  transform: translateY(-1px);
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
