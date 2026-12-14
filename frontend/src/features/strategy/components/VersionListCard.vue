<script setup lang="ts">
/** 策略详情左栏「历史版本」卡：列表、高亮、代码预览、切换/删除与运行中提示。 */
import { NAlert, NButton, NCard, NEmpty, NTag } from "naive-ui";
import type { StrategyVersion } from "../../../api/strategies";
import { fmtTime, kindLabel } from "../lib/detail_display";

defineProps<{
  versions: StrategyVersion[];
  currentVersion: number | null;
  selectedVersion: number | null;
  running: boolean;
  busy: string;
}>();

const emit = defineEmits<{
  select: [version: number];
  preview: [version: StrategyVersion];
  "switch-version": [version: number];
  "delete-version": [version: number];
}>();
</script>

<template>
  <n-card class="versions-card" title="历史版本">
    <div class="version-list">
      <div
        v-for="version in [...versions].reverse()"
        :key="version.version"
        class="version-row"
        :class="{ active: version.version === selectedVersion }"
        data-testid="version-row"
        @click="emit('select', version.version)"
      >
        <div class="version-head">
          <span class="version-tag num">v{{ version.version }}</span>
          <n-tag v-if="version.version === currentVersion" size="tiny" type="success" :bordered="false">
            当前
          </n-tag>
          <n-tag v-if="version.version === selectedVersion" size="tiny" :bordered="false">查看中</n-tag>
          <n-tag size="tiny" :bordered="false" type="default">{{ kindLabel(version.kind) }}</n-tag>
          <n-button
            size="tiny"
            text
            type="primary"
            class="version-code-btn"
            data-testid="version-code-preview"
            @click.stop="emit('preview', version)"
          >
            代码
          </n-button>
        </div>
        <div class="version-log">{{ version.changelog || "无说明" }}</div>
        <div class="version-meta num">{{ fmtTime(version.created_at) }}</div>
        <div v-if="version.version !== currentVersion" class="version-actions">
          <n-button
            size="tiny"
            :disabled="running || busy !== ''"
            @click.stop="emit('switch-version', version.version)"
          >
            设为当前
          </n-button>
          <n-button
            size="tiny"
            type="error"
            tertiary
            :disabled="running || busy !== ''"
            @click.stop="emit('delete-version', version.version)"
          >
            删除
          </n-button>
        </div>
      </div>
      <n-empty v-if="versions.length === 0" description="暂无版本" />
    </div>
    <n-alert v-if="running" type="info" :bordered="false" class="version-hint">
      运行中实例存在：禁止切换/删除版本，请先停止实例。
    </n-alert>
  </n-card>
</template>

<style scoped>
.versions-card {
  min-width: 0;
}
.version-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 560px;
  overflow: auto;
}
.version-row {
  padding: 8px;
  border-radius: 8px;
  border: 1px solid transparent;
  cursor: pointer;
}
.version-row:hover {
  background: var(--bg-hover);
}
.version-row.active {
  background: var(--accent-soft);
  border-color: var(--accent);
}
.version-head {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.version-tag {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--accent);
}
.version-log {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.version-meta {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.version-code-btn {
  margin-left: auto;
}
.version-actions {
  display: flex;
  gap: 6px;
  margin-top: 6px;
}
.version-hint {
  margin-top: 8px;
}
</style>
