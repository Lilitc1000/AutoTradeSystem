<script setup lang="ts">
/** 新建运行实例弹窗：版本、资金切片与按版本品种来源切换的只读/可编辑订阅区。
 *
 *  - 手动版本：保留可编辑「品种 + 周期」订阅草稿与校验，行为不变；
 *  - 自动跟踪版本：隐藏可编辑订阅，只读显示品种来源、条件摘要、周期与当前生效名单；
 *    提交只带版本与资金切片（订阅由后端按生效名单维护）。切换版本时清理旧错误。
 */
import { NAlert, NButton, NForm, NFormItem, NInput, NModal, NSelect, NSpace, type SelectOption } from "naive-ui";
import type { RollingUniversePolicy } from "../../../lib/rollingUniverse";
import type { SubscriptionDraft } from "../lib/detail_form";
import StrategyInstanceAutoScope from "./StrategyInstanceAutoScope.vue";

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
  auto: boolean;
  autoPolicy: RollingUniversePolicy | null;
  cycleText: string;
  currentMembersText: string;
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
    data-testid="strategy-instance-modal"
    @update:show="(value: boolean) => emit('update:show', value)"
    @after-leave="emit('closed')"
  >
    <n-form label-placement="top" size="small">
      <n-form-item label="策略版本">
        <n-select
          :value="version"
          :options="versionOptions"
          :disabled="busy"
          data-testid="instance-version-select"
          @update:value="(value: string | number | null) => emit('update:version', value)"
        />
      </n-form-item>

      <n-form-item v-if="!auto" label="订阅（品种 + 周期，来自执行计划）">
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
            <n-button size="tiny" text type="error" :disabled="busy || subscriptions.length <= 1" @click="emit('remove', index)"> 移除 </n-button>
          </div>
          <div class="subscription-actions">
            <n-button size="tiny" tertiary :disabled="busy" @click="emit('add')"> 添加订阅 </n-button>
            <span class="section-hint"> 默认按执行计划中的品种与评估周期预填；不需要的组合可移除。 </span>
          </div>
        </div>
      </n-form-item>

      <n-form-item v-else label="品种与周期（来自执行计划）">
        <strategy-instance-auto-scope :policy="autoPolicy" :cycle-text="cycleText" :current-members-text="currentMembersText" />
      </n-form-item>

      <n-form-item label="资金切片">
        <n-input :value="capital" :disabled="busy" placeholder="1000000" @update:value="(value: string) => emit('update:capital', value)" />
      </n-form-item>
      <n-alert type="info" :bordered="false" data-testid="instance-binding-hint">
        创建后默认为已停止状态，不校验交易账号；启动时自动绑定当前激活交易账号，由账号环境决定仿真/实盘。
      </n-alert>
      <n-alert v-if="error" type="error" :bordered="false" class="form-alert" data-testid="instance-create-error">
        {{ error }}
      </n-alert>
    </n-form>
    <template #footer>
      <n-space justify="end">
        <n-button size="small" :disabled="busy" @click="emit('update:show', false)">取消</n-button>
        <n-button size="small" type="primary" :loading="busy" :disabled="busy || pageBusy !== ''" data-testid="instance-submit" @click="emit('submit')">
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
@media (max-width: 760px) {
  .sub-symbol,
  .sub-interval {
    width: auto;
    flex: 1 1 0;
    min-width: 0;
  }
  .subscription-row {
    flex-wrap: wrap;
  }
}
</style>
