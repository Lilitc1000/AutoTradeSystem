<script setup lang="ts">
/** 策略详情「回测」tab：该策略的历史回测列表。 */
import { NAlert, NButton, NEmpty, NSpin, NTag } from "naive-ui";
import type { BacktestRunSummary } from "../../../api/backtest";
import { backtestStatusLabel } from "../../../lib/status_text";
import { fmtTime } from "../lib/detail_display";

defineProps<{
  runs: BacktestRunSummary[];
  loading: boolean;
  error: string | null;
}>();

const emit = defineEmits<{
  refresh: [];
  open: [runId: string];
}>();
</script>

<template>
  <div class="backtest-head">
    <span class="section-label">该策略历史回测</span>
    <n-button size="tiny" :loading="loading" @click="emit('refresh')">刷新</n-button>
  </div>
  <n-alert v-if="error" type="error" :bordered="false" class="page-alert">
    <div class="alert-row">
      <span>{{ error }}</span>
      <n-button size="tiny" tertiary @click="emit('refresh')">重试</n-button>
    </div>
  </n-alert>
  <n-spin :show="loading">
    <n-empty
      v-if="runs.length === 0 && !loading"
      description="该策略还没有回测记录"
      data-testid="strategy-backtests-empty"
    />
    <div
      v-for="item in runs"
      :key="item.run_id"
      class="backtest-row"
      role="button"
      tabindex="0"
      @click="emit('open', item.run_id)"
      @keydown.enter="emit('open', item.run_id)"
    >
      <span class="backtest-name">{{ item.strategy_name || item.run_id }}</span>
      <n-tag size="small" :bordered="false">{{ backtestStatusLabel(item.status) }}</n-tag>
      <span class="num muted">{{ item.progress }}%</span>
      <span class="num muted">v{{ item.param_version }}</span>
      <span class="num muted">{{ fmtTime(item.created_at) }}</span>
    </div>
  </n-spin>
</template>

<style scoped>
.backtest-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}
.backtest-row {
  display: grid;
  grid-template-columns: minmax(160px, 1fr) 90px 60px 60px 130px;
  gap: 8px;
  align-items: center;
  padding: 8px;
  border-bottom: 1px solid var(--border);
  border-radius: 6px;
  cursor: pointer;
}
.backtest-row:hover {
  background: var(--bg-hover);
}
.backtest-name {
  font-size: 12px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.muted {
  color: var(--text-tertiary);
}
</style>
