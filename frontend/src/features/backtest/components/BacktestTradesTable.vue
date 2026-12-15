<script setup lang="ts">
/** 回测交易明细表：分页、手续费展开、行点击定位 K 线。
 *
 *  组件只走 props/emits；分页加载/图表定位由父视图（useBacktestDetail）编排。
 */

import { ref } from "vue";
import { NAlert, NButton, NEmpty, NPagination, NSpin } from "naive-ui";
import type { BacktestTrade } from "../../../api/backtest";
import { pageSizeOptions } from "../../../shared/composables/usePagedList";
import { costValue, feeDetailRows } from "../lib/cost_display";
import { fmtNum, fmtTime, metricClass, offsetLabel, sideLabel } from "../lib/trade_display";

defineProps<{
  items: BacktestTrade[];
  total: number;
  loading: boolean;
  error: string | null;
  page: number;
  pageSize: number;
}>();

const emit = defineEmits<{
  "update:page": [page: number];
  "update:page-size": [size: number];
  "open-trade": [trade: BacktestTrade];
  retry: [page: number];
}>();

/** 每页条数中文选项：避免 Naive UI 默认的英文「100 / page」。 */
const PAGE_SIZE_OPTIONS = pageSizeOptions([100, 200, 500]);

/** 手续费明细展开状态；key 与成交行 v-for key 一致，避免分页后串行。 */
const expandedFeeRows = ref<Record<string, boolean>>({});

function tradeRowKey(trade: BacktestTrade, index: number): string {
  return `${trade.ts}-${index}`;
}

function toggleFeeDetail(key: string): void {
  expandedFeeRows.value = {
    ...expandedFeeRows.value,
    [key]: !expandedFeeRows.value[key],
  };
}
</script>

<template>
  <div class="trades-head">
    <span class="chart-note">点击成交行可在 K 线中定位该笔买卖点；手续费带 ▾ 可展开逐笔构成，无 ▾ 为旧任务/无逐笔明细。</span>
    <span class="chart-note num" data-testid="backtest-trades-total">共 {{ total }} 笔</span>
  </div>
  <n-alert v-if="error" type="error" :bordered="false" class="page-alert">
    <div class="alert-row">
      <span>{{ error }}</span>
      <n-button size="tiny" tertiary @click="emit('retry', page)">重试</n-button>
    </div>
  </n-alert>
  <div v-if="items.length" class="trade-table" data-testid="backtest-trade-table">
    <div class="trade-row trade-head-row">
      <span>时间</span><span>品种/合约</span><span>方向</span><span>开平</span><span>手数</span><span>价格</span><span>手续费</span><span>滑点</span
      ><span>盈亏</span>
    </div>
    <template v-for="(trade, index) in items" :key="tradeRowKey(trade, index)">
      <div
        class="trade-row trade-row-clickable"
        data-testid="backtest-trade-row"
        role="button"
        tabindex="0"
        :title="`查看 ${trade.symbol} ${fmtTime(trade.ts)} 的 K 线买卖点`"
        @click="emit('open-trade', trade)"
        @keydown.enter="emit('open-trade', trade)"
        @keydown.space.prevent="emit('open-trade', trade)"
      >
        <span class="num">{{ fmtTime(trade.ts) }}</span>
        <span class="num">{{ trade.symbol }} / {{ trade.contract }}</span>
        <span>{{ sideLabel(trade.direction) }}</span>
        <span>{{ offsetLabel(trade.offset) }}</span>
        <span class="num">{{ fmtNum(trade.quantity, 0) }}</span>
        <span class="num">{{ fmtNum(trade.price, 2) }}</span>
        <span class="num fee-cell" data-testid="backtest-trade-fee">
          <span
            v-if="trade.fee_detail"
            class="fee-toggle"
            role="button"
            tabindex="0"
            :aria-expanded="Boolean(expandedFeeRows[tradeRowKey(trade, index)])"
            data-testid="backtest-trade-fee-toggle"
            :title="expandedFeeRows[tradeRowKey(trade, index)] ? '收起手续费构成' : '展开手续费构成'"
            @click.stop="toggleFeeDetail(tradeRowKey(trade, index))"
            @keydown.enter.stop="toggleFeeDetail(tradeRowKey(trade, index))"
            @keydown.space.prevent.stop="toggleFeeDetail(tradeRowKey(trade, index))"
          >
            {{ fmtNum(trade.commission) }}
            <i class="fee-caret">{{ expandedFeeRows[tradeRowKey(trade, index)] ? "▴" : "▾" }}</i>
          </span>
          <template v-else>
            {{ fmtNum(trade.commission) }}
            <span class="fee-missing" title="无逐笔明细（旧任务），手续费不可展开" data-testid="backtest-trade-fee-missing">无明细</span>
          </template>
        </span>
        <span class="num" data-testid="backtest-trade-slippage">{{ costValue(trade.slippage_cost) }}</span>
        <span class="num" :class="metricClass(trade.pnl)" data-testid="backtest-trade-pnl">{{ fmtNum(trade.pnl) }}</span>
      </div>
      <div v-if="trade.fee_detail && expandedFeeRows[tradeRowKey(trade, index)]" class="fee-detail" data-testid="backtest-trade-fee-detail">
        <span v-for="row in feeDetailRows(trade) ?? []" :key="row.label" class="fee-detail-item">
          <span class="fee-detail-label">{{ row.label }}</span>
          <span class="num">{{ row.value }}</span>
        </span>
      </div>
    </template>
  </div>
  <n-spin v-else :show="loading">
    <n-empty description="暂无成交记录" class="chart-empty" />
  </n-spin>
  <div class="trade-pager">
    <n-pagination
      :page="page"
      :page-size="pageSize"
      size="small"
      :item-count="total"
      :page-sizes="PAGE_SIZE_OPTIONS"
      show-size-picker
      @update:page="emit('update:page', $event)"
      @update:page-size="emit('update:page-size', $event)"
    />
  </div>
</template>

<style scoped>
.trades-head {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  padding: 4px 0 6px;
}
.trade-table {
  border-top: 1px solid var(--border);
  overflow-x: auto;
}
/* 1440 详情卡内宽实测约 830px：840 仍有 10px 横向溢出，取 820 留余量，
   使 9 列与末列「盈亏」完整可见；更窄视口由 .trade-table overflow-x 横滚，页面不横滚。 */
.trade-row {
  display: grid;
  grid-template-columns: 1.4fr 1.1fr 0.5fr 0.7fr 0.5fr 0.8fr 1fr 0.85fr 0.9fr;
  gap: 8px;
  padding: 8px 4px;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
  min-width: 820px;
}
.trade-head-row {
  color: var(--text-tertiary);
  font-size: 11px;
}
.trade-row-clickable {
  cursor: pointer;
  border-radius: 4px;
}
.trade-row-clickable:hover,
.trade-row-clickable:focus-visible {
  background: var(--bg-hover);
  outline: none;
}
.fee-cell {
  white-space: nowrap;
}
.fee-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  color: var(--accent);
  border-radius: 3px;
}
.fee-toggle:hover,
.fee-toggle:focus-visible {
  background: var(--bg-hover);
  outline: none;
}
.fee-caret {
  font-style: normal;
  font-size: 10px;
  color: var(--text-tertiary);
}
.fee-missing {
  margin-left: 4px;
  font-size: 10px;
  color: var(--text-tertiary);
  cursor: help;
}
.fee-detail {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 18px;
  padding: 7px 12px;
  margin: -1px 0 6px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-hover);
  border-radius: 0 0 6px 6px;
  font-size: 11px;
  color: var(--text-secondary);
  min-width: 820px;
}
.fee-detail-item {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  white-space: nowrap;
}
.fee-detail-label {
  color: var(--text-tertiary);
}
.trade-pager {
  display: flex;
  justify-content: flex-end;
  margin-top: 10px;
}
</style>
