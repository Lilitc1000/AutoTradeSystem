<script setup lang="ts">
/** 回测任务列表卡：只走 props/emits，不 import store/API。
 *
 *  admin scope/owner 选择、行点击、取消、对比勾选；分页/详情由父视图编排。
 */

import { NButton, NCard, NCheckbox, NEmpty, NSelect, NSpace, NSpin, NTag } from "naive-ui";
import type { BacktestRunSummary } from "../../../api/backtest";
import { backtestStatusLabel } from "../../../lib/status_text";
import { runUniverseRowText } from "../../../lib/backtestUniverse";
import { formatRunRange } from "../../../lib/backtest_display";
import { fmtTime, statusType, strategyLabel } from "../lib/trade_display";

interface Props {
  runs: BacktestRunSummary[];
  loading: boolean;
  isAdmin: boolean;
  scope: string;
  scopeOptions: { label: string; value: string }[];
  ownerId: number | null;
  ownerOptions: { label: string; value: number }[];
  selectedRunId: string | null;
  compareIds: string[];
}

defineProps<Props>();

const emit = defineEmits<{
  "open-run": [runId: string];
  cancel: [run: BacktestRunSummary];
  "toggle-compare": [runId: string, checked: boolean];
  "scope-change": [value: string | number | null];
  "owner-change": [value: number | string | null];
}>();
</script>

<template>
  <n-card class="list-card" title="任务">
    <template #header-extra>
      <n-space v-if="isAdmin" :size="6">
        <n-select
          :value="scope"
          :options="scopeOptions"
          size="tiny"
          style="width: 96px"
          data-testid="backtest-scope"
          @update:value="emit('scope-change', $event)"
        />
        <n-select
          v-if="scope === 'owner'"
          :value="ownerId"
          :options="ownerOptions"
          size="tiny"
          style="width: 116px"
          placeholder="选择用户"
          data-testid="backtest-owner"
          @update:value="emit('owner-change', $event)"
        />
      </n-space>
    </template>
    <n-spin :show="loading">
      <div v-if="runs.length === 0 && !loading" class="empty-block">
        <n-empty description="还没有回测任务" />
      </div>
      <div
        v-for="item in runs"
        :key="item.run_id"
        class="run-item"
        :class="{ active: item.run_id === selectedRunId }"
        data-testid="backtest-run-row"
        @click="emit('open-run', item.run_id)"
      >
        <div class="run-head">
          <span class="run-head-left">
            <n-checkbox
              :checked="compareIds.includes(item.run_id)"
              size="small"
              @click.stop
              @update:checked="(checked: boolean) => emit('toggle-compare', item.run_id, checked)"
            />
            <span class="run-name">{{ strategyLabel(item) }}</span>
          </span>
          <n-tag size="small" :bordered="false" :type="statusType(item.status)">{{ backtestStatusLabel(item.status) }}</n-tag>
        </div>
        <div class="run-meta num">
          <span data-testid="backtest-run-universe">{{ runUniverseRowText(item) }}</span> · {{ item.progress }}%
        </div>
        <div class="run-meta num" data-testid="backtest-run-range">区间 {{ formatRunRange(item.start_date, item.end_date) }}</div>
        <div class="run-foot">
          <span class="run-meta num run-id-line" :title="item.run_id"> {{ fmtTime(item.created_at) }} · {{ item.run_id }} </span>
          <n-button
            v-if="item.status === 'PENDING' || item.status === 'RUNNING'"
            size="tiny"
            tertiary
            type="error"
            data-testid="backtest-run-cancel"
            @click.stop="emit('cancel', item)"
          >
            取消
          </n-button>
        </div>
      </div>
    </n-spin>
  </n-card>
</template>

<style scoped>
.run-item {
  padding: 9px 10px;
  border-radius: 8px;
  cursor: pointer;
  border: 1px solid transparent;
  margin-bottom: 4px;
}
.run-item:hover {
  background: var(--bg-hover);
}
.run-item.active {
  background: var(--accent-soft);
  border-color: var(--accent);
}
.run-head {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  align-items: center;
}
.run-head-left {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.run-name {
  font-size: 12px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.run-meta {
  margin-top: 3px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.run-id-line {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
