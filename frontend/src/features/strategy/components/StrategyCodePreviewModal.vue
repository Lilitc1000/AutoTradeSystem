<script setup lang="ts">
/** 历史版本源码只读预览弹窗（F-25）。 */
import { NButton, NModal, NSpace } from "naive-ui";
import type { StrategyVersion } from "../../../api/strategies";
import CodeEditor from "./CodeEditor.vue";
import { fmtTime } from "../lib/detail_display";

defineProps<{
  show: boolean;
  version: StrategyVersion | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
}>();
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    :title="`v${version?.version ?? '-'} 源码`"
    :style="{ width: 'var(--modal-w-lg)', maxWidth: 'var(--modal-viewport-cap)' }"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <div class="code-preview-meta num">
      {{ fmtTime(version?.created_at) }} · 版本指纹 {{ version?.code_hash?.slice(0, 12) ?? "-" }}
    </div>
    <code-editor
      :model-value="version?.code ?? ''"
      readonly
      height="420px"
      test-id="version-code-content"
    />
    <div v-if="!(version?.code ?? '').trim()" class="section-hint">该版本没有源码快照。</div>
    <template #footer>
      <n-space justify="end">
        <n-button size="small" @click="emit('update:show', false)">关闭</n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.code-preview-meta {
  margin-bottom: 6px;
  font-size: 11px;
  color: var(--text-tertiary);
}
</style>
