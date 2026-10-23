<script setup lang="ts">
/** 行情中心列表（P1）：全部主力合约 + 搜索 + 走势预览，点击进详情页。 */
import { computed, onMounted, onUnmounted, ref } from "vue";
import { useRouter } from "vue-router";
import { NInput, NSpin } from "naive-ui";
import { useMarketStore } from "../stores/market";
import Sparkline from "../components/Sparkline.vue";
import { changeClass, fmt, fmtPct } from "../lib/order";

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

function _open(symbol: string) {
  void router.push(`/market/${symbol}`);
}

let _quotePoll: number | null = null;

onMounted(() => {
  if (market.instruments.length === 0) void market.loadInstruments();
  // 列表页实时轮询（5s）：SSE 只订阅当前品种，列表需轮询兜底；
  // 批量接口一次请求覆盖全部品种（读 Redis 快照，开销极小）。
  const poll = () => {
    const syms = market.instruments.map((i) => i.symbol);
    if (syms.length > 0) void market.loadQuotes(syms);
  };
  poll();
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
        共 {{ market.instruments.length }} 个品种 · 走势预览为当日分时
      </span>
    </div>

    <n-spin :show="market.loading">
      <div class="market-grid">
        <div v-for="item in filtered" :key="item.symbol" class="market-card" @click="_open(item.symbol)">
          <div class="mc-head">
            <span class="mc-name">{{ item.name }}</span>
            <n-tag size="small" :bordered="false" type="info">{{ item.exchange }}</n-tag>
          </div>
          <div class="mc-symbol num text-tertiary">{{ item.symbol }}</div>
          <div class="mc-price num" :class="changeClass(item.change_pct)">
            {{ fmt(item.last_close) }}
            <span class="mc-pct">{{ fmtPct(item.change_pct) }}</span>
          </div>
          <div class="mc-spark">
            <Sparkline :values="item.today_closes?.length ? item.today_closes : (item.closes ?? [])" />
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
