/** 下单/平仓确认框（S-03/S-04/F-65/F-02）：全站唯一的交易确认交互。
 *
 *  约束：
 *  - `n-modal preset="dialog"` teleport 到 body 并垂直居中（F-65：NDialog 内联在
 *    卡片里会渲染到视口外）；480px 宽，1280×720 首屏完整可见；
 *  - 提交中禁止关闭/ESC/遮罩/重复点击；失败错误在弹窗内展示（V20），
 *    文案由调用方用 lib/errors 翻译（不得塞 API 原文）；
 *  - 只做展示与事件，不直接调 API：OrderPanel 与保护单等交易确认共用同一组件；
 *  - 图标语义统一（P2-UI-04）：撤单/平仓等破坏性操作显示警告图标，普通下单显示信息图标，
 *    同类后果操作不再出现「撤单有图标、平仓无图标」的不一致。
 */
<script setup lang="ts">
import { onBeforeUnmount, watch } from "vue";
import { NAlert, NModal } from "naive-ui";

const props = withDefaults(
  defineProps<{
    show: boolean;
    /** 标题：如“买开确认/平多确认”。 */
    title: string;
    /** 对象 + 动作 + 数量/价格（V12：不能只靠弹窗背景记单）。 */
    summary: string;
    submitting?: boolean;
    /** 已翻译的用户文案（含下一步）；null 不展示。 */
    error?: string | null;
    positiveText?: string;
    /** 破坏性/平仓操作：主按钮用红色。 */
    destructive?: boolean;
    /** 提交类错误自动消失（V19，5–8s）；0 = 不自动消失。 */
    errorAutoDismissMs?: number;
    /** 测试锚点前缀（默认 order-confirm，保护单等复用方传自己的前缀）。 */
    testId?: string;
  }>(),
  {
    submitting: false,
    error: null,
    positiveText: "确认提交",
    destructive: false,
    errorAutoDismissMs: 5000,
    testId: "order-confirm",
  },
);

const emit = defineEmits<{
  "update:show": [value: boolean];
  confirm: [];
  cancel: [];
  /** 提交类错误到时自动清除（弹窗保持打开，用户可重试/取消）。 */
  "dismiss-error": [];
}>();

let _errorTimer: ReturnType<typeof setTimeout> | null = null;

function _clearErrorTimer() {
  if (_errorTimer !== null) {
    clearTimeout(_errorTimer);
    _errorTimer = null;
  }
}

/** V19：提交类错误 5–8s 自动消失；V20：仍显示在弹窗内。 */
watch(
  () => props.error,
  (value) => {
    _clearErrorTimer();
    if (value && props.errorAutoDismissMs > 0) {
      _errorTimer = setTimeout(() => emit("dismiss-error"), props.errorAutoDismissMs);
    }
  },
);

onBeforeUnmount(_clearErrorTimer);

/** 提交中不允许取消/关闭：请求未返回就关闭会让用户误以为操作没发生。 */
function _requestClose() {
  if (props.submitting) return;
  emit("update:show", false);
  emit("cancel");
}

function _onShow(value: boolean) {
  if (!value) _requestClose();
}

function _positive() {
  if (props.submitting) return;
  emit("confirm");
}
</script>

<template>
  <n-modal
    :show="show"
    preset="dialog"
    :type="destructive ? 'warning' : 'info'"
    :title="title"
    :positive-text="positiveText"
    negative-text="取消"
    :mask-closable="!submitting"
    :close-on-esc="!submitting"
    :closable="!submitting"
    :positive-button-props="{ loading: submitting, type: destructive ? 'error' : 'primary' }"
    :negative-button-props="{ disabled: submitting }"
    :style="{ width: '480px', maxWidth: '94vw' }"
    @update:show="_onShow"
    @positive-click="_positive"
    @negative-click="_requestClose"
  >
    <div class="confirm-body" :data-testid="`${testId}-modal`">
      <div class="confirm-summary" :data-testid="`${testId}-summary`">{{ summary }}</div>
      <n-alert
        v-if="error"
        type="error"
        class="confirm-error"
        :data-testid="`${testId}-error`"
      >
        {{ error }}
      </n-alert>
      <div v-if="submitting" class="confirm-busy text-tertiary">
        提交中，请勿关闭页面…
      </div>
    </div>
  </n-modal>
</template>

<style scoped>
.confirm-body {
  font-size: 13px;
}
.confirm-summary {
  color: var(--text-primary);
  line-height: 1.7;
  word-break: break-all;
}
.confirm-error {
  margin-top: 12px;
}
.confirm-busy {
  margin-top: 8px;
  font-size: 12px;
}
</style>
