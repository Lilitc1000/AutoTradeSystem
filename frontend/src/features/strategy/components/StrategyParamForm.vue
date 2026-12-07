<script setup lang="ts">
/** 策略参数值表单（R-24/R-03）：只显示 schema 的 label/title，不显示内部 key。
 *
 *  - 输入控件按 `ParamField.type` 选择（enum/bool/数字/文本），没有任何 JSON 文本域；
 *  - 新建常用策略、自定义策略、策略详情共用；回测参数表单保持原实现，不强行合并；
 *  - label 由调用方保证非空（自定义 schema 在后端/前端均强制 label）；
 *  - `errors` 是字段级中文错误（key = 参数内部 key），用 n-form-item feedback 就近展示；
 *  - `readonly` 用于运行中实例/只读版本，动态生效（详情页 running 变化时直接传下来）。
 */
import { NFormItem, NInput, NInputNumber, NSelect, NSwitch, type SelectOption } from "naive-ui";
import type { ParamField } from "../../../lib/paramsSchema";

const props = withDefaults(
  defineProps<{
    fields: ParamField[];
    values: Record<string, unknown>;
    errors?: Record<string, string | null | undefined>;
    readonly?: boolean;
    testId?: string;
  }>(),
  { errors: () => ({}), readonly: false, testId: "strategy-param-form" },
);

const emit = defineEmits<{
  change: [key: string, value: unknown];
}>();

function fieldValue(field: ParamField): unknown {
  const current = props.values[field.key];
  return current !== undefined ? current : field.defaultValue;
}

function numberValue(field: ParamField): number | null {
  const raw = fieldValue(field);
  if (raw === null || raw === undefined || raw === "") return null;
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : null;
}

function textValue(field: ParamField): string {
  const raw = fieldValue(field);
  return raw === null || raw === undefined ? "" : String(raw);
}

function optionsOf(field: ParamField): SelectOption[] {
  return field.options as SelectOption[];
}

function errorOf(field: ParamField): string | null {
  return props.errors[field.key] ?? null;
}
</script>

<template>
  <div class="param-form" :data-testid="testId">
    <n-form-item
      v-for="field in fields"
      :key="field.key"
      :label="field.label"
      :validation-status="errorOf(field) ? 'error' : undefined"
      :feedback="errorOf(field) ?? undefined"
    >
      <div class="field-block" :data-control="field.type" :data-testid="`param-field-${field.key}`">
        <n-select
          v-if="field.type === 'enum'"
          :value="fieldValue(field) as string | number | null"
          :options="optionsOf(field)"
          :disabled="readonly"
          placeholder="请选择"
          @update:value="(value: string | number | null) => emit('change', field.key, value)"
        />
        <n-switch
          v-else-if="field.type === 'bool'"
          :value="Boolean(fieldValue(field))"
          :disabled="readonly"
          @update:value="(value: boolean) => emit('change', field.key, value)"
        />
        <n-input-number
          v-else-if="field.type === 'int' || field.type === 'float'"
          :value="numberValue(field)"
          :min="field.min ?? undefined"
          :max="field.max ?? undefined"
          :step="field.step ?? undefined"
          :precision="field.type === 'int' ? 0 : undefined"
          :disabled="readonly"
          style="width: 100%"
          @update:value="(value: number | null) => emit('change', field.key, value)"
        />
        <n-input
          v-else
          :value="textValue(field)"
          :disabled="readonly"
          @update:value="(value: string) => emit('change', field.key, value)"
        />
        <div v-if="field.description" class="field-hint">{{ field.description }}</div>
      </div>
    </n-form-item>
  </div>
</template>

<style scoped>
.param-form {
  display: flex;
  flex-direction: column;
}
.field-block {
  width: 100%;
}
.field-hint {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-tertiary);
}
</style>
