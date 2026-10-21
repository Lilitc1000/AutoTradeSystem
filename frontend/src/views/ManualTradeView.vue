<script setup lang="ts">
/** 快速下单（P1）：品种选择 + 下单面板（对价/挂价/市价/最新价 + 三键）。 */
import { computed, onMounted, onUnmounted, ref } from "vue";
import { NCard, NSelect, NSpace, NTag } from "naive-ui";
import { useAccountStore } from "../stores/account";
import { useMarketStore } from "../stores/market";
import OrderPanel from "../components/OrderPanel.vue";
import OrderBook from "../components/OrderBook.vue";

const account = useAccountStore();
const market = useMarketStore();
const symbol = ref("rb");

const options = computed(() =>
  market.instruments.map((i) => ({ label: `${i.name} ${i.symbol}`, value: i.symbol })),
);
const quote = computed(() => market.quotes[symbol.value] ?? null);

onMounted(async () => {
  await Promise.all([market.loadInstruments(), account.refresh()]);
  await market.refreshQuote(symbol.value);
  market.watchSymbol(symbol.value);
});
onUnmounted(() => market.stopWatch());

// 切换品种时刷新行情
async function _onSymbolChange(value: string) {
  symbol.value = value;
  await market.refreshQuote(value);
  market.watchSymbol(value);
}
</script>

<template>
  <div class="manual-page">
    <div class="manual-grid">
      <OrderPanel :contract="symbol + '2701'" :quote="quote" :positions="account.positions" />
      <n-card class="side" size="small" title="品种">
        <n-space vertical :size="12">
          <n-select :value="symbol" :options="options" filterable placeholder="选择品种" @update:value="_onSymbolChange" />
          <div>
            <div class="side-title">五档盘口</div>
            <OrderBook :quote="quote" />
          </div>
          <n-tag size="small" :bordered="false" type="info">人工优先：只过基础校验，不经策略风控</n-tag>
        </n-space>
      </n-card>
    </div>
  </div>
</template>

<style scoped>
.manual-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.manual-grid {
  display: grid;
  grid-template-columns: 380px 1fr;
  gap: 12px;
  align-items: start;
}
.side {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.side-title {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 8px;
}
@media (max-width: 900px) {
  .manual-grid {
    grid-template-columns: 1fr;
  }
}
</style>
