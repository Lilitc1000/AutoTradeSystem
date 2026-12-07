<script setup lang="ts">
/** 策略详情中栏外壳：版本头、只读/运行/IR/CODE 提示、统一 tab 容器。
 *
 *  tab 内容由父视图以具名 slot 注入，组件本身不持有编辑器状态。
 */
import { NAlert, NCard, NTabPane, NTabs } from "naive-ui";
import type { StrategyKind, StrategyVersion } from "../../../api/strategies";

const props = defineProps<{
  selected: StrategyVersion | null;
  currentVersion: number | null;
  legacy: boolean;
  running: boolean;
  kind: StrategyKind;
  canModifyVersion: boolean;
  formError: string | null;
  editorTab: "rules" | "params" | "code" | "monitor" | "backtest";
}>();

const emit = defineEmits<{
  "update:editor-tab": [value: string | number];
  "clear-form-error": [];
}>();

function onTab(value: string | number): void {
  emit("update:editor-tab", value);
}
</script>

<template>
  <n-card class="editor-card">
    <div class="editor-head">
      <div>
        <span class="editor-title">v{{ props.selected?.version ?? "-" }}</span>
        <span v-if="props.selected?.version === props.currentVersion" class="editor-sub">当前版本</span>
        <span v-else class="editor-sub">历史版本（保存将创建新版本）</span>
      </div>
      <span class="editor-meta num">{{ props.selected?.code_hash?.slice(0, 12) ?? "-" }}</span>
    </div>

    <n-alert v-if="props.legacy" type="warning" :bordered="false" class="editor-alert">
      历史策略（LEGACY）只读：规则、参数与源码仅展示，不提供“用旧运行时试跑”入口。
    </n-alert>
    <n-alert v-else-if="props.running" type="info" :bordered="false" class="editor-alert">
      该策略存在运行中实例：代码、参数与风控只读；停止实例后可编辑并保存新版本。
    </n-alert>
    <n-alert v-else-if="props.kind === 'IR'" type="info" :bordered="false" class="editor-alert">
      IR 规则/条件/状态机只读；可调整参数后保存新版本（PLAN/IR 随版本冻结）。
    </n-alert>
    <n-alert v-else-if="props.kind === 'CODE'" type="info" :bordered="false" class="editor-alert">
      可编辑源码与参数并保存新版本；PLAN 元数据随版本冻结，源码入口类与 PLAN 规则按顺序一一对应。
    </n-alert>
    <n-alert v-else-if="!props.canModifyVersion" type="info" :bordered="false" class="editor-alert">
      该版本为只读快照。
    </n-alert>
    <n-alert
      v-if="props.formError"
      type="error"
      closable
      :bordered="false"
      class="editor-alert"
      @close="emit('clear-form-error')"
    >
      {{ props.formError }}
    </n-alert>

    <n-tabs :value="props.editorTab" type="line" @update:value="onTab">
      <n-tab-pane name="rules" tab="规则">
        <slot name="rules" />
      </n-tab-pane>
      <n-tab-pane name="params" tab="参数">
        <slot name="params" />
      </n-tab-pane>
      <n-tab-pane name="code" tab="源码">
        <slot name="code" />
      </n-tab-pane>
      <n-tab-pane name="monitor" tab="实例监控">
        <slot name="monitor" />
      </n-tab-pane>
      <n-tab-pane name="backtest" tab="回测">
        <slot name="backtest" />
      </n-tab-pane>
    </n-tabs>
  </n-card>
</template>

<style scoped>
.editor-card {
  min-width: 0;
}
.editor-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  margin-bottom: 8px;
}
.editor-title {
  font-size: 15px;
  font-weight: 600;
}
.editor-sub {
  margin-left: 8px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.editor-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.editor-alert {
  margin-bottom: 8px;
}
</style>
