<script setup lang="ts">
/** 新建实例弹窗自动跟踪只读区：品种来源、条件摘要、周期、当前生效名单与提示。
 *
 *  只读展示；不提供手动订阅编辑。当前生效名单取不到时显示启动说明，不显示空/假数量。
 */
import { computed } from "vue";
import { NAlert } from "naive-ui";
import {
  ROLLING_MODAL_SUBSCRIPTION_HINT,
  ROLLING_PERMISSION_NOTE,
  policyIncludesGate,
  rollingPolicySummary,
  type RollingUniversePolicy,
} from "../../../lib/rollingUniverse";

const props = defineProps<{
  policy: RollingUniversePolicy | null;
  cycleText: string;
  currentMembersText: string;
}>();

const gate = computed(() => policyIncludesGate(props.policy));
const summary = computed(() => (props.policy ? rollingPolicySummary(props.policy) : "自动跟踪（按生效名单自动维护）"));
</script>

<template>
  <div class="auto-subscription" data-testid="instance-auto-subscription">
    <div class="auto-row">
      <span class="auto-k">品种</span>
      <span>自动跟踪（按生效名单自动维护）</span>
    </div>
    <div class="auto-row" data-testid="instance-auto-policy">
      <span class="auto-k">跟踪条件</span>
      <span>{{ summary }}</span>
    </div>
    <div class="auto-row" data-testid="instance-auto-cycle">
      <span class="auto-k">周期</span>
      <span class="num">{{ props.cycleText }}</span>
    </div>
    <div class="auto-current num" data-testid="instance-auto-current-members">{{ props.currentMembersText }}</div>
    <n-alert type="info" :bordered="false" class="auto-alert" data-testid="instance-auto-hint">{{ ROLLING_MODAL_SUBSCRIPTION_HINT }}</n-alert>
    <n-alert v-if="gate" type="warning" :bordered="false" class="auto-alert" data-testid="instance-auto-gate-warning">{{ ROLLING_PERMISSION_NOTE }}</n-alert>
  </div>
</template>

<style scoped>
.auto-subscription {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.auto-row {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  word-break: break-word;
}
.auto-k {
  flex: 0 0 60px;
  color: var(--text-tertiary);
}
.auto-current {
  padding-top: 2px;
  color: var(--text-primary);
  font-weight: 500;
}
.auto-alert {
  margin-top: 2px;
}
@media (max-width: 760px) {
  .auto-row {
    flex-direction: column;
    gap: 1px;
  }
  .auto-k {
    flex: none;
  }
}
</style>
