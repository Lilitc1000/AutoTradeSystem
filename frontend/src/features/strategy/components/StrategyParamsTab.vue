<script setup lang="ts">
/** 策略详情「参数」tab：版本 schema 驱动的结构化表单与保存脚注。 */
import { NButton, NEmpty, NForm } from "naive-ui";
import type { StrategyKind } from "../../../api/strategies";
import type { ParamField } from "../../../lib/paramsSchema";
import StrategyParamForm from "./StrategyParamForm.vue";

defineProps<{
  paramFields: ParamField[];
  paramFormValues: Record<string, unknown>;
  paramVisibleErrors: Record<string, string | null>;
  canModifyVersion: boolean;
  kind: StrategyKind;
}>();

const emit = defineEmits<{
  change: [key: string, value: unknown];
  "open-code": [];
}>();
</script>

<template>
  <n-form label-placement="top" size="small">
    <n-empty v-if="paramFields.length === 0" description="该版本未声明可表单化参数" />
    <strategy-param-form
      v-else
      :fields="paramFields"
      :values="paramFormValues"
      :errors="paramVisibleErrors"
      :readonly="!canModifyVersion"
      @change="(key: string, value: unknown) => emit('change', key, value)"
    />
  </n-form>
  <div class="params-foot">
    <span>参数由版本 schema 驱动；保存新版本时随版本冻结。</span>
    <n-button v-if="kind !== 'IR'" size="tiny" tertiary @click="emit('open-code')">
      查看源码 / 参数定义
    </n-button>
  </div>
</template>

<style scoped>
.params-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border);
  font-size: 11px;
  color: var(--text-tertiary);
}
</style>
