<script setup lang="ts">
/** 向导确认页自动跟踪摘要：跟踪条件、评估与生效、参考名单与权限提示。
 *
 *  纯展示组件：参考名单摘要按预览状态给出“X 个…”或“暂未取得参考名单，不影响创建”，
 *  不把条件已修改/加载失败的旧预览当作最新；权限提示仅在含门槛分组时显示。
 */
import { computed } from "vue";
import {
  ROLLING_EVALUATION_NOTE,
  ROLLING_PERMISSION_NOTE,
  policyIncludesGate,
  previewConfirmText,
  rollingPolicySummary,
  type RollingPreviewError,
  type RollingPreviewResponse,
  type RollingUniversePolicy,
} from "../../../lib/rollingUniverse";

const props = defineProps<{
  policy: RollingUniversePolicy | null;
  preview: RollingPreviewResponse | null;
  loading: boolean;
  error: RollingPreviewError | null;
  dirty: boolean;
}>();

const summary = computed(() => (props.policy ? rollingPolicySummary(props.policy) : "自动跟踪"));
const reference = computed(() =>
  previewConfirmText(props.preview, {
    loading: props.loading,
    error: props.error,
    dirty: props.dirty,
  }),
);
const gate = computed(() => policyIncludesGate(props.policy));
</script>

<template>
  <div class="rule-item" data-testid="wizard-confirm-tracking">
    <span class="rule-label">跟踪条件</span><span>{{ summary }}</span>
  </div>
  <div class="rule-item" data-testid="wizard-confirm-evaluation">
    <span class="rule-label">评估与生效</span><span>{{ ROLLING_EVALUATION_NOTE }}</span>
  </div>
  <div class="rule-item" data-testid="wizard-confirm-reference">
    <span class="rule-label">参考名单</span><span>{{ reference }}</span>
  </div>
  <div v-if="gate" class="rule-item" data-testid="wizard-confirm-gate-warning">
    <span class="rule-label">权限提示</span><span>{{ ROLLING_PERMISSION_NOTE }}</span>
  </div>
</template>

<style scoped>
.rule-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.rule-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
.rule-item > span:last-child {
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-primary);
  word-break: break-word;
}
</style>
