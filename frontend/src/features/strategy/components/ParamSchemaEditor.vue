<script setup lang="ts">
/** 自定义策略「参数定义」行编辑器（R-24）：结构化输入，禁止 JSON 文本域。
 *
 *  - 变量名允许展示（代码里要引用），参数值表单只显示显示名称；
 *  - 行 → params_schema 的转换与中文校验在 `lib/paramsSchema.ts`，
 *    本组件只负责增删改行与类型切换；
 *  - 类型切换时清空与目标类型不匹配的字段，避免隐藏的脏值。
 */
import { NButton, NInput, NSelect } from "naive-ui";
import {
  emptyParamDefinition,
  type ParamDefinitionDraft,
  type ParamFieldType,
} from "../../../lib/paramsSchema";

const props = defineProps<{ modelValue: ParamDefinitionDraft[] }>();
const emit = defineEmits<{ "update:modelValue": [value: ParamDefinitionDraft[]] }>();

const TYPE_OPTIONS: { label: string; value: ParamFieldType }[] = [
  { label: "整数", value: "int" },
  { label: "小数", value: "float" },
  { label: "开关", value: "bool" },
  { label: "文本", value: "string" },
  { label: "枚举", value: "enum" },
];

function update(index: number, patch: Partial<ParamDefinitionDraft>) {
  const next = props.modelValue.map((item, idx) => (idx === index ? { ...item, ...patch } : item));
  emit("update:modelValue", next);
}

function onTypeChange(index: number, type: ParamFieldType) {
  update(index, {
    type,
    defaultValue: "",
    min: "",
    max: "",
    ...(type === "enum" ? {} : { options: "" }),
  });
}

function addRow() {
  emit("update:modelValue", [...props.modelValue, emptyParamDefinition()]);
}

function removeRow(index: number) {
  emit(
    "update:modelValue",
    props.modelValue.filter((_, idx) => idx !== index),
  );
}
</script>

<template>
  <div class="schema-editor" data-testid="param-schema-editor">
    <div v-if="modelValue.length === 0" class="schema-empty">
      还没有参数定义。至少添加一个参数，或创建无参策略。
    </div>
    <div v-for="(item, index) in modelValue" :key="index" class="schema-row">
      <div class="schema-row-head">
        <span class="row-index num">参数 {{ index + 1 }}</span>
        <n-button size="tiny" tertiary type="error" @click="removeRow(index)">移除</n-button>
      </div>
      <div class="schema-grid">
        <label class="schema-field">
          <span class="schema-label">变量名</span>
          <n-input
            :value="item.key"
            size="small"
            placeholder="fast_window"
            @update:value="(value: string) => update(index, { key: value })"
          />
        </label>
        <label class="schema-field">
          <span class="schema-label">显示名称</span>
          <n-input
            :value="item.label"
            size="small"
            placeholder="快线周期"
            @update:value="(value: string) => update(index, { label: value })"
          />
        </label>
        <label class="schema-field">
          <span class="schema-label">类型</span>
          <n-select
            :value="item.type"
            :options="TYPE_OPTIONS"
            size="small"
            @update:value="(value: ParamFieldType) => onTypeChange(index, value)"
          />
        </label>
        <label class="schema-field">
          <span class="schema-label">默认值</span>
          <n-input
            :value="item.defaultValue"
            size="small"
            :placeholder="item.type === 'bool' ? 'true 或 false' : item.type === 'enum' ? '选项之一' : '可选'"
            @update:value="(value: string) => update(index, { defaultValue: value })"
          />
        </label>
        <label v-if="item.type === 'int' || item.type === 'float'" class="schema-field">
          <span class="schema-label">最小值</span>
          <n-input
            :value="item.min"
            size="small"
            placeholder="可选"
            @update:value="(value: string) => update(index, { min: value })"
          />
        </label>
        <label v-if="item.type === 'int' || item.type === 'float'" class="schema-field">
          <span class="schema-label">最大值</span>
          <n-input
            :value="item.max"
            size="small"
            placeholder="可选"
            @update:value="(value: string) => update(index, { max: value })"
          />
        </label>
        <label v-if="item.type === 'enum'" class="schema-field schema-field-wide">
          <span class="schema-label">选项（逗号分隔）</span>
          <n-input
            :value="item.options"
            size="small"
            placeholder="上涨, 下跌, 震荡"
            @update:value="(value: string) => update(index, { options: value })"
          />
        </label>
      </div>
    </div>
    <n-button size="small" tertiary @click="addRow">添加参数</n-button>
  </div>
</template>

<style scoped>
.schema-editor {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.schema-empty {
  padding: 8px 10px;
  border: 1px dashed var(--border);
  border-radius: 6px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.schema-row {
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
}
.schema-row-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}
.row-index {
  font-size: 11px;
  color: var(--text-tertiary);
}
.schema-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
.schema-field {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.schema-field-wide {
  grid-column: span 2;
}
.schema-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
@media (max-width: 760px) {
  .schema-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
