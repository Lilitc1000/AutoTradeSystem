<script setup lang="ts">
/** 策略详情「源码」tab：CodeMirror 源码编辑 + 版本冻结的 schema 只读列表。 */
import { NEmpty } from "naive-ui";
import type { ParamField } from "../../../lib/paramsSchema";
import { paramTypeLabel } from "../../../lib/paramsSchema";
import CodeEditor from "./CodeEditor.vue";

const props = defineProps<{
  code: string;
  canModifyVersion: boolean;
  paramFields: ParamField[];
}>();

const emit = defineEmits<{
  "update:code": [value: string];
}>();

function onCode(value: string): void {
  emit("update:code", value);
}
</script>

<template>
  <div class="code-head">
    <span class="section-label">单文件策略代码</span>
    <span class="section-hint">运行检查在隔离环境执行样例模拟；保存/启动前强制通过。</span>
  </div>
  <code-editor
    :model-value="props.code"
    :readonly="!props.canModifyVersion"
    height="420px"
    test-id="strategy-code"
    @update:model-value="onCode"
  />
  <div class="schema-list">
    <div class="schema-list-title">参数定义（随版本冻结）</div>
    <n-empty v-if="props.paramFields.length === 0" description="该版本未声明参数" />
    <div v-for="field in props.paramFields" :key="field.key" class="schema-row">
      <span class="schema-label">{{ field.label }}</span>
      <span class="schema-type num">{{ paramTypeLabel(field.type) }}</span>
      <span v-if="field.description" class="schema-desc">{{ field.description }}</span>
    </div>
    <div class="section-hint">新增/修改参数定义请通过新建策略向导；当前版本编辑只保留已冻结的参数定义。</div>
  </div>
</template>

<style scoped>
.code-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}
.schema-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 8px;
}
.schema-list-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}
.schema-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 4px 0;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
}
.schema-label {
  min-width: 120px;
  font-weight: 600;
}
.schema-type {
  color: var(--text-tertiary);
}
.schema-desc {
  color: var(--text-secondary);
}
</style>
