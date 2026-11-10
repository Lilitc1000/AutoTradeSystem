<script setup lang="ts">
/** 统一错误提示（S-12）：中文主文案 + 下一步 +（可选）恢复动作。
 *
 *  - 提交类错误传 `auto-dismiss-ms=5000`，5s 后自动消失；
 *  - 阻断类错误保持 `auto-dismiss-ms=0`（默认），可手动关闭并给出恢复动作；
 *  - `busy=true`（提交中）时禁止关闭，避免请求未完成提示先消失；
 *  - 原始 API 错误只放在外层 title 属性里供排查，不渲染到界面。
 */
import { computed, onBeforeUnmount, watch } from "vue";
import { NAlert, NButton } from "naive-ui";
import { parseError, type ErrorInfo } from "../lib/errors";

const props = withDefaults(
  defineProps<{
    message: string | ErrorInfo | null;
    type?: "error" | "warning" | "info";
    /** 0 = 不自动消失（阻断类）。 */
    autoDismissMs?: number;
    closable?: boolean;
    /** 提交中：禁止手动关闭。 */
    busy?: boolean;
    actionText?: string;
    dataTestid?: string;
  }>(),
  {
    type: "error",
    autoDismissMs: 0,
    closable: true,
    busy: false,
    actionText: undefined,
    dataTestid: undefined,
  },
);

const emit = defineEmits<{ close: []; action: [] }>();

const info = computed<ErrorInfo | null>(() => {
  if (props.message === null) return null;
  return typeof props.message === "string" ? parseError(props.message) : props.message;
});

let _timer: ReturnType<typeof setTimeout> | null = null;

function _clearTimer() {
  if (_timer !== null) {
    clearTimeout(_timer);
    _timer = null;
  }
}

watch(
  () => [props.message, props.autoDismissMs] as const,
  () => {
    _clearTimer();
    if (info.value === null || props.autoDismissMs <= 0) return;
    _timer = setTimeout(() => {
      _timer = null;
      emit("close");
    }, props.autoDismissMs);
  },
  { immediate: true },
);

onBeforeUnmount(_clearTimer);

function _close() {
  if (props.busy) return;
  _clearTimer();
  emit("close");
}
</script>

<template>
  <n-alert
    v-if="info"
    :type="type"
    :title="info.title"
    :closable="closable && !busy"
    :data-testid="dataTestid"
    class="error-notice"
    style="margin-bottom: 10px"
    @close="_close"
  >
    <div class="error-notice-body" :title="info.raw">
      <span v-if="info.hint" class="error-notice-hint">{{ info.hint }}</span>
      <n-button v-if="actionText" size="tiny" tertiary :disabled="busy" @click="emit('action')">
        {{ actionText }}
      </n-button>
    </div>
  </n-alert>
</template>

<style scoped>
.error-notice-body {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.error-notice-hint {
  color: var(--text-secondary);
}
</style>
