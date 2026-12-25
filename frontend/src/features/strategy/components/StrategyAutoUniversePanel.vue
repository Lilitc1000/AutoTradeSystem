<script setup lang="ts">
/** 新建策略向导自动跟踪区：条件表单 + 评估与生效说明 + 参考名单卡。
 *
 *  受控展示组件：只把条件变更/刷新预览事件交给向导草稿，不直连 API；
 *  手动选择模式下不渲染本组件，原品种树与提示保持不变。
 */
import { computed } from "vue";
import { NAlert } from "naive-ui";
import RollingUniverseFields from "../../../components/RollingUniverseFields.vue";
import RollingUniversePreview from "../../../components/RollingUniversePreview.vue";
import {
  ROLLING_EVALUATION_NOTES,
  type RollingPreviewError,
  type RollingPreviewResponse,
  type RollingUniverseDraftFields,
  type RollingUniverseFieldErrors,
} from "../../../lib/rollingUniverse";

const props = defineProps<{
  fields: RollingUniverseDraftFields;
  errors: RollingUniverseFieldErrors;
  preview: RollingPreviewResponse | null;
  previewLoading: boolean;
  previewError: RollingPreviewError | null;
  previewDirty: boolean;
  previewExpired: boolean;
}>();

const fallbackWindowDays = computed(() => {
  const value = Number(props.fields.windowTradingDays);
  return Number.isInteger(value) && value > 0 ? value : undefined;
});

const emit = defineEmits<{
  "update:groups": [value: string[]];
  "update:window": [value: string];
  "update:turnover": [value: string];
  "refresh-preview": [];
}>();
</script>

<template>
  <div class="auto-universe-panel" data-testid="wizard-auto-universe">
    <rolling-universe-fields
      :eligibility-groups="fields.eligibilityGroups"
      :window-trading-days="fields.windowTradingDays"
      :min-turnover-yi="fields.minTurnoverYi"
      :errors="errors"
      @update:eligibility-groups="(value: string[]) => emit('update:groups', value)"
      @update:window-trading-days="(value: string) => emit('update:window', value)"
      @update:min-turnover-yi="(value: string) => emit('update:turnover', value)"
    />
    <n-alert type="info" :bordered="false" class="eval-notes" data-testid="rolling-evaluation-notes">
      <ul class="eval-list">
        <li v-for="(note, index) in ROLLING_EVALUATION_NOTES" :key="index">{{ note }}</li>
      </ul>
    </n-alert>
    <rolling-universe-preview
      :preview="preview"
      :loading="previewLoading"
      :error="previewError"
      :dirty="previewDirty"
      :expired="previewExpired"
      :window-days="fallbackWindowDays"
      @refresh="emit('refresh-preview')"
    />
  </div>
</template>

<style scoped>
.auto-universe-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-top: 10px;
  min-width: 0;
}
.eval-notes {
  margin: 0;
}
.eval-list {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 12px;
  line-height: 1.6;
}
@media (max-width: 760px) {
  .auto-universe-panel {
    gap: 10px;
  }
}
</style>
