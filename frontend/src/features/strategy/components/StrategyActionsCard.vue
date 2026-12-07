<script setup lang="ts">
/** 策略详情右栏「操作」卡：运行检查/保存/启停全部/新建实例/删除策略。 */
import { NAlert, NButton, NCard, NDivider, NSpace } from "naive-ui";
import type { InstanceSummary } from "../../../api/strategies";

defineProps<{
  currentVersion: number | null;
  summary: InstanceSummary;
  busy: string;
  legacy: boolean;
  canModifyVersion: boolean;
  hasInstances: boolean;
  actionError: string | null;
}>();

const emit = defineEmits<{
  check: [];
  "cancel-check": [];
  save: [];
  "start-all": [];
  "stop-all": [];
  "open-instance": [];
  "delete-strategy": [];
  "clear-error": [];
}>();
</script>

<template>
  <n-card class="actions-card" title="操作">
    <div class="action-meta">
      <span>当前版本 <b class="num">v{{ currentVersion ?? "-" }}</b></span>
      <span>实例 <b class="num">{{ summary.running }}/{{ summary.total }}</b></span>
    </div>

    <n-space vertical :size="8">
      <n-button
        block
        secondary
        :loading="busy === 'check'"
        :disabled="busy !== '' || legacy"
        @click="emit('check')"
      >
        运行检查
      </n-button>
      <n-button
        v-if="busy === 'check'"
        block
        size="tiny"
        tertiary
        data-testid="run-check-cancel"
        @click="emit('cancel-check')"
      >
        取消检查
      </n-button>
      <n-button
        block
        secondary
        data-testid="save-version"
        :loading="busy === 'save'"
        :disabled="!canModifyVersion || busy !== ''"
        @click="emit('save')"
      >
        保存新版本
      </n-button>
      <template v-if="hasInstances">
        <n-button
          v-if="summary.status !== 'running'"
          block
          type="primary"
          data-testid="start-all"
          :loading="busy === 'start'"
          :disabled="busy !== '' || legacy"
          :title="legacy ? '历史策略需迁移后运行' : undefined"
          @click="emit('start-all')"
        >
          启动全部实例
        </n-button>
        <n-button
          v-if="summary.status !== 'stopped'"
          block
          type="error"
          data-testid="stop-all"
          :loading="busy === 'stop'"
          :disabled="busy !== ''"
          @click="emit('stop-all')"
        >
          停止全部实例
        </n-button>
      </template>
      <n-alert v-else type="info" :bordered="false">
        该策略没有实例，请先新建实例再启动。
      </n-alert>
      <n-button
        block
        secondary
        :disabled="busy !== '' || legacy"
        :title="legacy ? '历史策略需迁移后运行' : undefined"
        @click="emit('open-instance')"
      >
        新建实例
      </n-button>
    </n-space>

    <n-divider />
    <n-button
      block
      type="error"
      tertiary
      :loading="busy === 'delete-strategy'"
      :disabled="busy !== ''"
      @click="emit('delete-strategy')"
    >
      删除策略
    </n-button>

    <n-alert
      v-if="actionError"
      type="error"
      closable
      :bordered="false"
      class="action-alert"
      data-testid="action-error"
      @close="emit('clear-error')"
    >
      {{ actionError }}
    </n-alert>
  </n-card>
</template>

<style scoped>
.actions-card {
  min-width: 0;
}
.action-meta {
  display: flex;
  justify-content: space-between;
  margin-bottom: 10px;
  font-size: 12px;
  color: var(--text-secondary);
}
.action-alert {
  margin-top: 10px;
}
</style>
