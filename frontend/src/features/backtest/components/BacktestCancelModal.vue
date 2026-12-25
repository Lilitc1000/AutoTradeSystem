<script setup lang="ts">
/** 取消回测任务确认弹窗：提交中禁止关闭/掩码点击。 */

import { NButton, NModal, NSpace } from "naive-ui";
import type { BacktestRunSummary } from "../../../api/backtest";
import { runUniverseSummaryText } from "../../../lib/backtestUniverse";
import { strategyLabel } from "../lib/trade_display";

defineProps<{
  show: boolean;
  target: BacktestRunSummary | null;
  cancelling: boolean;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  close: [];
  confirm: [];
}>();
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="取消回测任务"
    style="width: 480px; max-width: 94vw"
    data-testid="backtest-cancel-modal"
    :mask-closable="!cancelling"
    :close-on-esc="!cancelling"
    :closable="!cancelling"
    @update:show="emit('update:show', $event)"
  >
    <div class="confirm-body">
      <p>
        确定取消回测任务 <span class="num">{{ target?.run_id }}</span>？
      </p>
      <p class="muted">
        {{ target ? strategyLabel(target) : "" }} · <span data-testid="backtest-cancel-universe">{{ target ? runUniverseSummaryText(target) : "" }}</span>
      </p>
      <p class="muted">取消提交后任务会在检查点停止，已完成部分不会回滚。</p>
    </div>
    <template #footer>
      <n-space justify="end">
        <n-button size="small" :disabled="cancelling" @click="emit('close')">保留任务</n-button>
        <n-button size="small" type="error" :loading="cancelling" data-testid="backtest-cancel-confirm" @click="emit('confirm')">确认取消</n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.num {
  font-variant-numeric: tabular-nums;
}
.confirm-body p {
  margin: 0 0 8px;
  font-size: 13px;
}
.confirm-body .muted {
  color: var(--text-tertiary);
  font-size: 12px;
}
</style>
