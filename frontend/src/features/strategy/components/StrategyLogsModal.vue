<script setup lang="ts">
/** 策略实例运行日志弹窗：加载中可取消、失败可重试。 */
import { NAlert, NButton, NEmpty, NModal, NSpin, NTag } from "naive-ui";
import type { StrategyLogItem } from "../../../api/strategies";
import { humanizePendingText } from "../../../lib/status_text";
import { fmtTime } from "../lib/detail_display";

defineProps<{
  show: boolean;
  instanceId: string;
  logs: StrategyLogItem[];
  loading: boolean;
  error: string | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  cancel: [];
  retry: [];
  closed: [];
}>();
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    :title="`运行日志 · ${instanceId}`"
    :style="{ width: 'var(--modal-w-lg)', maxWidth: 'var(--modal-viewport-cap)' }"
    @update:show="(value: boolean) => emit('update:show', value)"
    @after-leave="emit('closed')"
  >
    <template #header-extra>
      <n-button
        v-if="loading"
        size="tiny"
        tertiary
        data-testid="logs-cancel"
        @click="emit('cancel')"
      >
        取消加载
      </n-button>
    </template>
    <n-spin :show="loading">
      <n-alert v-if="error" type="error" :bordered="false" class="form-alert" data-testid="logs-error">
        <div class="alert-row">
          <span>{{ error }}</span>
          <n-button size="tiny" tertiary @click="emit('retry')">重试</n-button>
        </div>
      </n-alert>
      <n-empty v-else-if="logs.length === 0 && !loading" description="暂无日志" />
      <div v-for="(log, index) in logs" :key="`${log.ts}-${index}`" class="log-row">
        <span class="log-time num">{{ fmtTime(log.ts) }}</span>
        <n-tag
          size="small"
          :bordered="false"
          :type="log.level === 'ERROR' ? 'error' : log.level === 'WARNING' ? 'warning' : 'info'"
        >
          {{ log.level }}
        </n-tag>
        <span class="log-message">{{ humanizePendingText(log.message) }}</span>
      </div>
    </n-spin>
  </n-modal>
</template>

<style scoped>
.form-alert {
  margin-top: 8px;
}
.log-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 7px 0;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
}
.log-time {
  flex-shrink: 0;
  color: var(--text-tertiary);
  font-size: 11px;
}
.log-message {
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
