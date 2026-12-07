<script setup lang="ts">
/** 新建回测参数表单（F5-B3）：按版本 schema 渲染，不展示 JSON 文本域。 */

import type { SelectOption } from "naive-ui";
import { NFormItem, NInput, NInputNumber, NSelect, NSwitch } from "naive-ui";
import type { ParamField } from "../../../lib/paramsSchema";

const props = defineProps<{
  fields: ParamField[];
  values: Record<string, unknown>;
}>();

const emit = defineEmits<{ "set-param": [key: string, value: unknown] }>();

function paramValue(field: ParamField): unknown {
  const raw = props.values[field.key];
  return raw !== undefined ? raw : field.defaultValue;
}

function numberValue(field: ParamField): number | null {
  const raw = paramValue(field);
  if (raw === null || raw === undefined || raw === "") return null;
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : null;
}

function textValue(field: ParamField): string {
  const raw = paramValue(field);
  return raw === null || raw === undefined ? "" : String(raw);
}

/** schema enum → Naive UI Select 选项（lib 类型与组件联合类型不共享，显式收窄）。 */
function paramOptions(field: ParamField): SelectOption[] {
  return field.options as SelectOption[];
}
</script>

<template>
  <div v-if="fields.length" class="param-form" data-testid="backtest-param-form">
    <n-form-item v-for="field in fields" :key="field.key" :label="field.label">
      <div class="field-block">
        <n-select
          v-if="field.type === 'enum'"
          :value="paramValue(field) as string | number | null"
          :options="paramOptions(field)"
          @update:value="(value: string | number | null) => emit('set-param', field.key, value)"
        />
        <n-switch
          v-else-if="field.type === 'bool'"
          :value="Boolean(paramValue(field))"
          @update:value="(value: boolean) => emit('set-param', field.key, value)"
        />
        <n-input-number
          v-else-if="field.type === 'int' || field.type === 'float'"
          :value="numberValue(field)"
          :min="field.min ?? undefined"
          :max="field.max ?? undefined"
          :step="field.step ?? undefined"
          :precision="field.type === 'int' ? 0 : undefined"
          style="width: 100%"
          @update:value="(value: number | null) => emit('set-param', field.key, value)"
        />
        <n-input
          v-else
          :value="textValue(field)"
          @update:value="(value: string) => emit('set-param', field.key, value)"
        />
        <div v-if="field.description" class="field-hint">{{ field.description }}</div>
      </div>
    </n-form-item>
  </div>
  <div v-else class="param-empty">该版本未声明参数 schema，将使用版本默认参数。</div>
</template>

<style scoped>
.field-block { width: 100%; }
.field-hint { margin-top: 4px; font-size: 11px; color: var(--text-tertiary); }
.param-empty { padding: 10px 12px; border: 1px dashed var(--border); border-radius: 8px; color: var(--text-tertiary); font-size: 12px; }
</style>
