<script setup lang="ts">
/** 回测对比弹窗：展示已选任务的关键指标与策略/版本。 */

import { computed } from "vue";
import { NAlert, NEmpty, NModal, NSpin } from "naive-ui";
import type { BacktestReport, BacktestRunSummary } from "../../../api/backtest";
import { runUniverseRowText } from "../../../lib/backtestUniverse";
import { strategyLabel } from "../lib/trade_display";

const props = defineProps<{
  show: boolean;
  loading: boolean;
  error: string | null;
  reports: { run: BacktestRunSummary; report: BacktestReport | null }[];
}>();

const emit = defineEmits<{ "update:show": [value: boolean] }>();

function reportValueMissing(item: BacktestReport | null, key: string): boolean {
  return !item || item.metrics[key] === undefined || item.metrics[key] === null;
}

const compareRows = computed(() => {
  const rows = props.reports;
  const val = (item: BacktestReport | null, key: string) => {
    if (!item) return "-";
    const value = item.metrics[key];
    return value === undefined || value === null ? "-" : String(value);
  };
  const metricRow = (label: string, key: string, suffix = "") => ({
    label,
    values: rows.map((row) => (reportValueMissing(row.report, key) ? "-" : `${val(row.report, key)}${suffix}`)),
  });
  return [
    {
      label: "品种",
      values: rows.map((row) => runUniverseRowText(row.run, row.report)),
    },
    metricRow("总收益", "total_return_pct", "%"),
    metricRow("最大回撤", "max_drawdown_pct", "%"),
    metricRow("夏普", "sharpe"),
    metricRow("胜率", "win_rate_pct", "%"),
    metricRow("交易数", "trade_count"),
    {
      label: "换月 verified / unverified",
      values: rows.map((row) => {
        const cfg = row.report?.config;
        return cfg ? `${cfg.roll_verified ?? 0} / ${cfg.roll_unverified ?? 0}` : "-";
      }),
    },
  ];
});
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="回测对比"
    style="width: var(--modal-w-lg); max-width: var(--modal-viewport-cap)"
    @update:show="emit('update:show', $event)"
  >
    <n-spin :show="loading">
      <n-alert v-if="error" type="warning" :bordered="false" class="page-alert">{{ error }}</n-alert>
      <div v-if="reports.length < 2" class="empty-block">
        <n-empty description="至少选择 2 个已完成任务" />
      </div>
      <div v-else class="compare-table">
        <div class="compare-row compare-head" :style="{ gridTemplateColumns: `150px repeat(${reports.length}, minmax(140px, 1fr))` }">
          <span>指标</span>
          <span v-for="row in reports" :key="row.run.run_id" class="num">{{ row.run.run_id }}</span>
        </div>
        <div
          v-for="row in compareRows"
          :key="row.label"
          class="compare-row"
          :style="{ gridTemplateColumns: `150px repeat(${reports.length}, minmax(140px, 1fr))` }"
        >
          <span>{{ row.label }}</span>
          <span v-for="(value, index) in row.values" :key="`${row.label}-${index}`" class="num">{{ value }}</span>
        </div>
        <div class="compare-row" :style="{ gridTemplateColumns: `150px repeat(${reports.length}, minmax(140px, 1fr))` }">
          <span>策略 / 版本</span>
          <span v-for="row in reports" :key="`meta-${row.run.run_id}`" class="num"> {{ strategyLabel(row.run) }} / v{{ row.run.param_version }} </span>
        </div>
      </div>
    </n-spin>
  </n-modal>
</template>

<style scoped>
.page-alert {
  margin-bottom: 10px;
}
.num {
  font-variant-numeric: tabular-nums;
}
.compare-table {
  overflow-x: auto;
}
.compare-row {
  display: grid;
  gap: 8px;
  padding: 8px 4px;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
  align-items: center;
  min-width: 620px;
}
.compare-head {
  color: var(--text-tertiary);
  font-size: 11px;
}
</style>
