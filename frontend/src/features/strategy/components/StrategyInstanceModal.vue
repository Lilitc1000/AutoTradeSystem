<script setup lang="ts">
/** 策略详情「新建运行实例」弹窗：版本、结构化订阅（品种+周期）与资金切片。 */
import {
  NAlert,
  NButton,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
  type SelectOption,
} from "naive-ui";
import type { SubscriptionDraft } from "../lib/detail_form";

defineProps<{
  show: boolean;
  busy: boolean;
  version: number;
  capital: string;
  versionOptions: { label: string; value: number }[];
  subscriptions: SubscriptionDraft[];
  symbolOptions: SelectOption[];
  intervalOptions: SelectOption[];
  error: string | null;
  pageBusy: string;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  "update:version": [value: string | number | null];
  "update:capital": [value: string];
  "update-subscription": [index: number, patch: Partial<SubscriptionDraft>];
  add: [];
  remove: [index: number];
  submit: [];
  closed: [];
}>();
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="新建运行实例"
    :style="{ width: 'var(--modal-w-md)', maxWidth: 'var(--modal-viewport-cap)' }"
    :mask-closable="!busy"
    :close-on-esc="!busy"
    :closable="!busy"
    @update:show="(value: boolean) => emit('update:show', value)"
    @after-leave="emit('closed')"
  >
    <n-form label-placement="top" size="small">
      <n-form-item label="策略版本">
        <n-select
          :value="version"
          :options="versionOptions"
          :disabled="busy"
          @update:value="(value: string | number | null) => emit('update:version', value)"
        />
      </n-form-item>
      <n-form-item label="订阅（品种 + 周期，来自 PLAN）">
        <div class="subscription-block">
          <div
            v-for="(row, index) in subscriptions"
            :key="`${index}-${row.symbol}-${row.interval}`"
            class="subscription-row"
            :data-testid="`instance-subscription-${index}`"
          >
            <n-select
              :value="row.symbol || null"
              :options="symbolOptions"
              size="small"
              placeholder="品种"
              :disabled="busy"
              class="sub-symbol"
              @update:value="(value: string) => emit('update-subscription', index, { symbol: value })"
            />
            <n-select
              :value="row.interval || null"
              :options="intervalOptions"
              size="small"
              placeholder="周期"
              :disabled="busy"
              class="sub-interval"
              @update:value="(value: string) => emit('update-subscription', index, { interval: value })"
            />
            <n-button
              size="tiny"
              text
              type="error"
              :disabled="busy || subscriptions.length <= 1"
              @click="emit('remove', index)"
            >
              移除
            </n-button>
          </div>
          <div class="subscription-actions">
            <n-button size="tiny" tertiary :disabled="busy" @click="emit('add')">
              添加订阅
            </n-button>
            <span class="section-hint">
              默认按 PLAN 品种 × 评估周期预填；不需要的组合可移除。
            </span>
          </div>
        </div>
      </n-form-item>
      <n-form-item label="资金切片">
        <n-input
          :value="capital"
          :disabled="busy"
          placeholder="1000000"
          @update:value="(value: string) => emit('update:capital', value)"
        />
      </n-form-item>
      <n-alert type="info" :bordered="false" data-testid="instance-binding-hint">
        创建后默认为已停止状态，不校验交易账号；启动时自动绑定当前激活交易账号，由账号环境决定仿真/实盘。
      </n-alert>
      <n-alert
        v-if="error"
        type="error"
        :bordered="false"
        class="form-alert"
        data-testid="instance-create-error"
      >
        {{ error }}
      </n-alert>
    </n-form>
    <template #footer>
      <n-space justify="end">
        <n-button size="small" :disabled="busy" @click="emit('update:show', false)">取消</n-button>
        <n-button
          size="small"
          type="primary"
          :loading="busy"
          :disabled="busy || pageBusy !== ''"
          @click="emit('submit')"
        >
          创建实例
        </n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.subscription-block {
  width: 100%;
  max-height: 220px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.subscription-row {
  display: flex;
  align-items: center;
  gap: 6px;
}
.sub-symbol {
  width: 160px;
}
.sub-interval {
  width: 150px;
}
.subscription-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.form-alert {
  margin-top: 8px;
}
</style>
