<script setup lang="ts">
/** 交易保护控制确认弹窗（暂停新开仓 / 全部暂停 / 恢复）。
 *
 *  展示组件：只负责原因必填、管理员全局作用域选择与提交事件，不直接调 API。
 *  二次确认必须含动作 + 对象 + 影响范围；提交中禁止关闭/重复提交；错误留在弹窗内。
 */
import { computed, ref, watch } from "vue";
import { NAlert, NButton, NCheckbox, NInput, NModal, NTag } from "naive-ui";
import type { TradeGuardControlScope, TradeGuardMode } from "../../api/trade_guard";
import { controlButtonText, controlImpactText, controlTitle, tradeGuardModeLabel, tradeGuardModeTagType } from "./view";

const props = defineProps<{
  show: boolean;
  mode: TradeGuardMode;
  accountId: number;
  accountName: string;
  isAdmin: boolean;
  /** 当前全局/本账号/生效模式，仅用于弹窗内提示背景。 */
  effectiveMode: TradeGuardMode;
  globalMode: TradeGuardMode;
  accountMode: TradeGuardMode;
  saving: boolean;
  /** 服务端错误（由父组件用 errorText 翻译后传入）。 */
  error: string | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  submit: [payload: { scope: TradeGuardControlScope; mode: TradeGuardMode; reason: string }];
}>();

const reason = ref("");
const globalScope = ref(false);
const localError = ref<string | null>(null);

const shownError = computed(() => props.error ?? localError.value);
const impact = computed(() => controlImpactText(props.mode, globalScope.value ? "global" : "account", props.accountName));
const positiveType = computed<"primary" | "warning" | "error">(() =>
  props.mode === "HALT_ALL" ? "error" : props.mode === "SUSPEND_OPEN" ? "warning" : "primary",
);

/** 每次打开重置：原因/作用域/错误，不带上次残留。 */
watch(
  () => props.show,
  (show) => {
    if (!show) return;
    reason.value = "";
    globalScope.value = false;
    localError.value = null;
  },
);

function requestClose(): void {
  if (props.saving) return;
  emit("update:show", false);
}

function submit(): void {
  if (props.saving) return;
  localError.value = null;
  const text = reason.value.trim();
  if (text === "") {
    localError.value = "请填写操作原因（必填，用于审计留痕）";
    return;
  }
  if (text.length > 200) {
    localError.value = "操作原因不能超过 200 字";
    return;
  }
  emit("submit", {
    scope: props.isAdmin && globalScope.value ? "global" : "account",
    mode: props.mode,
    reason: text,
  });
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    :title="controlTitle(mode)"
    :style="{ width: 'var(--modal-w-sm)', maxWidth: 'var(--modal-viewport-cap)' }"
    :mask-closable="!saving"
    :close-on-esc="!saving"
    :closable="!saving"
    data-testid="trade-guard-control-modal"
    @update:show="(value: boolean) => (value ? emit('update:show', true) : requestClose())"
  >
    <div class="tg-control">
      <div class="tg-control-impact" data-testid="tg-control-impact">{{ impact }}</div>

      <div class="tg-control-current">
        <span>
          当前生效：
          <n-tag size="small" :bordered="false" :type="tradeGuardModeTagType(effectiveMode)" data-testid="tg-control-effective">
            {{ tradeGuardModeLabel(effectiveMode) }}
          </n-tag>
        </span>
        <span class="text-tertiary" data-testid="tg-control-modes">
          全局 {{ tradeGuardModeLabel(globalMode) }} · 本账号 {{ tradeGuardModeLabel(accountMode) }}
        </span>
      </div>

      <div v-if="isAdmin" class="tg-control-scope">
        <n-checkbox v-model:checked="globalScope" :disabled="saving" data-testid="tg-control-global"> 作用于全局（所有账号） </n-checkbox>
        <div class="tg-field-hint">
          默认仅作用于当前账号；全局控制仅管理员可操作，并会影响所有账号的新开仓。当前生效模式取全局与本账号中较严者，如恢复后仍受限请检查另一作用域。
        </div>
      </div>

      <div class="tg-control-field">
        <div class="tg-control-label">操作原因 <span class="tg-required">*</span></div>
        <n-input
          v-model:value="reason"
          type="textarea"
          :maxlength="200"
          show-count
          :autosize="{ minRows: 2, maxRows: 4 }"
          :disabled="saving"
          placeholder="请填写操作原因（必填，用于审计留痕）"
          data-testid="tg-control-reason"
        />
      </div>

      <n-alert v-if="shownError" type="error" :bordered="false" class="tg-control-error" data-testid="tg-control-error">
        {{ shownError }}
      </n-alert>

      <div class="tg-modal-actions">
        <n-button :disabled="saving" data-testid="tg-control-cancel" @click="requestClose">取消</n-button>
        <n-button :type="positiveType" :loading="saving" data-testid="tg-control-submit" @click="submit">
          {{ controlButtonText(mode) }}
        </n-button>
      </div>
    </div>
  </n-modal>
</template>

<style scoped>
.tg-control {
  display: flex;
  flex-direction: column;
  gap: 12px;
  font-size: 13px;
}
.tg-control-impact {
  line-height: 1.7;
  color: var(--text-primary);
}
.tg-control-current {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 12px;
  color: var(--text-secondary);
  font-size: 12px;
}
.tg-control-scope {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.tg-control-label {
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: 4px;
}
.tg-required {
  color: var(--error);
}
.tg-field-hint {
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-tertiary);
}
.tg-control-error {
  margin: 0;
}
.tg-modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 4px;
}
</style>
