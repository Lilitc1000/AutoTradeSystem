<script setup lang="ts">
/** 行情中心列表（P1）：全部主力合约 + 搜索 + 走势预览，点击进详情页。 */
import { computed, onMounted, onUnmounted, ref } from "vue";
import { useRouter } from "vue-router";
import { NInput, NSpin } from "naive-ui";
import { useMarketStore } from "../stores/market";
import Sparkline from "../components/Sparkline.vue";
import type { InstrumentItem } from "../api/market";
import { changeClass, fmt, fmtPct } from "../lib/order";
import { quoteChangePct, quoteLast } from "../lib/quote";
import { CATEGORY_ORDER, categoryOf, type Category } from "../lib/product_categories";

const market = useMarketStore();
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

/** 列表盘中价格：优先实时快照（SSE tick + 5s 批量轮询），无快照才回退日线收盘（F-18）。
 *  ⚠️ 实时价不能配日线涨幅：快照算不出涨幅时用昨收补算，仍算不出显示 `--`。
 */
function liveLast(item: InstrumentItem): number | null {
  return quoteLast(market.quotes[item.symbol]) ?? item.last_close;
}

function livePct(item: InstrumentItem): number | null {
  const quote = market.quotes[item.symbol];
  if (!quote) return item.change_pct;
  const pct = quoteChangePct(quote);
  if (pct !== null) return pct;
  const last = quoteLast(quote);
  const base = item.prev_close;
  if (last === null || base === null || base <= 0) return null;
  return Math.round(((last - base) / base) * 10_000) / 100;
}

let _quotePoll: number | null = null;

onMounted(() => {
  // 列表页实时轮询（5s）：SSE 只订阅当前品种，列表需轮询兜底；
  // 批量接口一次请求覆盖全部品种（读 Redis 快照，开销极小）。
  const poll = () => {
    const syms = market.instruments.map((i) => i.symbol);
    if (syms.length > 0) void market.loadQuotes(syms);
  };
  if (market.instruments.length === 0) {
    // 品种加载完立即拉一次快照，别让首屏空等 5s
    void market.loadInstruments().then(poll);
  } else {
    poll();
  }
  _quotePoll = window.setInterval(poll, 5000);
});

onUnmounted(() => {
  if (_quotePoll !== null) window.clearInterval(_quotePoll);
});
</script>

<template>
  <div class="market-page">
    <div class="market-toolbar">
      <n-input v-model:value="keyword" placeholder="搜索品种代码或名称，如 rb / 螺纹钢" clearable style="max-width: 360px" />
      <span class="text-tertiary" style="font-size: 12px">
        {{ countText }} · 走势预览为当日分时
      </span>
    </div>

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
            <div class="mc-spark">
              <Sparkline
                :values="item.today_closes?.length ? item.today_closes : (item.closes ?? [])"
                :ts="item.today_closes?.length ? item.today_ts : undefined"
                :symbol="item.symbol"
                :day-start="item.today_closes?.length && item.day_start ? new Date(item.day_start).getTime() : null"
                :up="
                  livePct(item) === null || livePct(item) === 0
                    ? null
                    : Number(livePct(item)) > 0
                "
              />
            </div>
          </div>
        </div>
      </div>
      <div v-if="filtered.length === 0 && !market.loading" class="market-empty text-tertiary">
        未找到匹配品种
      </div>
    </n-spin>
  </div>
</template>

<style scoped>
.market-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.market-toolbar {
  display: flex;
  align-items: center;
  gap: 14px;
}
.market-group {
  margin-bottom: 18px;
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
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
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
.mc-spark {
  margin-top: 8px;
}
.market-empty {
  text-align: center;
  padding: 40px 0;
  font-size: 13px;
}
</style>
