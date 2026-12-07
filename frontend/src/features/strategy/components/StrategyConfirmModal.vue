<script setup lang="ts">
/** 版本/策略/实例停止的统一内容型确认弹窗（禁止 window.confirm）。 */
import { NAlert, NButton, NModal, NSpace } from "naive-ui";

defineProps<{
  show: boolean;
  title: string;
  consequence: string;
  busy: boolean;
  error: string | null;
  version: number | null;
  instanceId: string | null;
  strategyName: string;
  ownerText: string;
  confirmText: string;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  close: [];
  accept: [];
}>();
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    :title="title"
    :style="{ width: 'var(--modal-w-sm)', maxWidth: 'var(--modal-viewport-cap)' }"
    :mask-closable="!busy"
    :close-on-esc="!busy"
    :closable="!busy"
    data-testid="confirm-dialog"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <div class="confirm-body">
      <div class="confirm-row">
        <span class="confirm-label">策略</span>
        <span class="confirm-value">{{ strategyName }}</span>
      </div>
      <div class="confirm-row">
        <span class="confirm-label">归属</span>
        <span class="confirm-value">{{ ownerText }}</span>
      </div>
      <div v-if="version !== null && version !== undefined" class="confirm-row">
        <span class="confirm-label">版本</span>
        <span class="confirm-value num">v{{ version }}</span>
      </div>
      <div v-if="instanceId" class="confirm-row">
        <span class="confirm-label">实例</span>
        <span class="confirm-value num">{{ instanceId }}</span>
      </div>
      <p class="confirm-consequence">{{ consequence }}</p>
      <n-alert
        v-if="error"
        type="error"
        :bordered="false"
        class="confirm-error"
        data-testid="confirm-error"
      >
        {{ error }}
      </n-alert>
    </div>
    <template #footer>
      <n-space justify="end">
        <n-button
          size="small"
          :disabled="busy"
          data-testid="confirm-cancel"
          @click="emit('close')"
        >
          取消
        </n-button>
        <n-button
          size="small"
          type="error"
          :loading="busy"
          :disabled="busy"
          data-testid="confirm-accept"
          @click="emit('accept')"
        >
          {{ confirmText }}
        </n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.confirm-body {
  font-size: 13px;
}
.confirm-row {
  display: flex;
  gap: 12px;
  padding: 6px 0;
  border-bottom: 1px solid var(--border);
}
.confirm-label {
  flex: 0 0 44px;
  color: var(--text-tertiary);
}
.confirm-value {
  min-width: 0;
  color: var(--text-primary);
  word-break: break-all;
}
.confirm-consequence {
  margin: 10px 0 0;
  color: var(--text-secondary);
  line-height: 1.6;
}
.confirm-error {
  margin-top: 10px;
}
</style>
