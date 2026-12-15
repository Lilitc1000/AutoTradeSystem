<script setup lang="ts">
/** K 线指标参数入口按钮（主图/副图工具条共用）。 */
import { NButton } from "naive-ui";

const emit = defineEmits<{ click: [] }>();
</script>

<template>
  <n-button size="tiny" quaternary circle title="指标参数设置" @click="emit('click')">
    <template #icon>
      <svg viewBox="0 0 16 16" width="13" height="13" fill="currentColor" aria-hidden="true">
        <path
          d="M8 5.2A2.8 2.8 0 1 0 8 10.8A2.8 2.8 0 1 0 8 5.2zM13.6 9.4l1.3.8a.5.5 0 0 1-.1.9l-1.2.4a6.4 6.4 0 0 1-.7 1.6l.6 1.1a.5.5 0 0 1-.6.7l-1.3-.3a6.4 6.4 0 0 1-1.4 1v1.2a.5.5 0 0 1-1 0v-1.2a6.4 6.4 0 0 1-1.4-1l-1.3.3a.5.5 0 0 1-.6-.7l.6-1.1a6.4 6.4 0 0 1-.7-1.6l-1.2-.4a.5.5 0 0 1-.1-.9l1.3-.8a6.4 6.4 0 0 1 0-1.9L2.5 6.7a.5.5 0 0 1 .1-.9l1.2-.4a6.4 6.4 0 0 1 .7-1.6l-.6-1.1a.5.5 0 0 1 .6-.7l1.3.3a6.4 6.4 0 0 1 1.4-1V.1a.5.5 0 0 1 1 0v1.2a6.4 6.4 0 0 1 1.4 1l1.3-.3a.5.5 0 0 1 .6.7l-.6 1.1a6.4 6.4 0 0 1 .7 1.6l1.2.4a.5.5 0 0 1 .1.9l-1.3.8a6.4 6.4 0 0 1 0 1.9z"
        />
      </svg>
    </template>
  </n-button>
</template>
