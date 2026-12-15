<script setup lang="ts">
/** 换月事件折叠表：只展示报告已记录的换月事件，缺失成本标“不适用”。 */

import { NCollapse, NCollapseItem, NTag } from "naive-ui";
import type { BacktestRollEvent } from "../lib/markers";
import { rollCostCell, rollSourceLabel, rollSourceType } from "../lib/cost_display";
import { fmtNum, fmtTime } from "../lib/trade_display";

defineProps<{ events: BacktestRollEvent[] }>();
</script>

<template>
  <n-collapse v-if="events.length" class="roll-collapse">
    <n-collapse-item :title="`换月事件（${events.length}）`" name="rolls">
      <div class="roll-table">
        <div class="roll-row roll-head-row">
          <span>时间</span><span>品种</span><span>旧合约 → 新合约</span><span>旧价</span><span>新价</span><span>来源</span><span>成本</span>
        </div>
        <div v-for="(event, index) in events" :key="`${event.symbol}-${event.ts}-${index}`" class="roll-row">
          <span class="num">{{ fmtTime(event.ts) }}</span>
          <span class="num">{{ event.symbol }}</span>
          <span class="num">{{ event.old_contract }} → {{ event.new_contract }}</span>
          <span class="num">{{ fmtNum(event.old_price, 2) }}</span>
          <span class="num">{{ fmtNum(event.new_price, 2) }}</span>
          <n-tag size="tiny" :bordered="false" :type="rollSourceType(event)">{{ rollSourceLabel(event) }}</n-tag>
          <span class="num" data-testid="backtest-roll-cost">{{ rollCostCell(event.cost) }}</span>
        </div>
      </div>
    </n-collapse-item>
  </n-collapse>
</template>

<style scoped>
.roll-collapse {
  margin-top: 14px;
}
.roll-table {
  border-top: 1px solid var(--border);
  overflow-x: auto;
}
.roll-row {
  display: grid;
  grid-template-columns: 1.1fr 0.6fr 1.6fr 0.8fr 0.8fr 1.1fr 0.9fr;
  gap: 8px;
  padding: 7px 4px;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
  align-items: center;
  min-width: 780px;
}
.roll-head-row {
  color: var(--text-tertiary);
  font-size: 11px;
}
</style>
