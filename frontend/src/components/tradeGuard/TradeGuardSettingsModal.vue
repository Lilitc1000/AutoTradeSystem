<script setup lang="ts">
/** 交易保护设置弹窗：阈值/单笔手数上限 + 管理员程序化实盘确认。
 *
 *  展示组件：表单状态、前端校验与提交事件；API 调用与“先配置后审批”的保存顺序由父组件负责。
 *  - 后端校验仍是最终权威（正整数、warn <= block、max_order_lots > 0、审批依据必填）；
 *  - 错误显示在弹窗内、提交中禁止关闭/重复提交；管理员字段仅管理员可见；
 *  - 表单单列、每行一字段；阈值区可滚动，页脚按钮始终可见。
 */
import { computed, reactive, ref, watch } from "vue";
import { NAlert, NButton, NCheckbox, NForm, NFormItem, NInput, NInputNumber, NModal } from "naive-ui";
import type { TradeGuardConfig, TradeGuardStatusView } from "../../api/trade_guard";
import {
  TRADE_GUARD_CONFIG_FIELDS,
  configDraftFrom,
  environmentLabel,
  validateTradeGuardApproval,
  validateTradeGuardConfig,
  type TradeGuardConfigDraft,
  type TradeGuardConfigField,
  type TradeGuardSettingsSubmit,
} from "./view";

const props = defineProps<{
  show: boolean;
  status: TradeGuardStatusView | null;
  accountName: string;
  isAdmin: boolean;
  saving: boolean;
  /** 服务端错误（父组件已翻译为可读文案）。 */
  error: string | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  submit: [payload: TradeGuardSettingsSubmit];
}>();

const draft = reactive<TradeGuardConfigDraft>(configDraftFrom(null));
const fieldErrors = reactive<Partial<Record<keyof TradeGuardConfig, string>>>({});
const localError = ref<string | null>(null);
const approvalApproved = ref(false);
const approvalReference = ref("");

const shownError = computed(() => props.error ?? localError.value);
const configError = computed(() => props.status?.config ?? null);

const groups = computed(() => {
  const grouped = new Map<string, TradeGuardConfigField[]>();
  for (const field of TRADE_GUARD_CONFIG_FIELDS) {
    const list = grouped.get(field.group) ?? [];
    list.push(field);
    grouped.set(field.group, list);
  }
  return Array.from(grouped.entries()).map(([title, fields]) => ({ title, fields }));
});

const approvalHint = computed(() => {
  const approval = props.status?.approval;
  if (!approval) return "实盘账号新开仓需要程序化实盘确认；未确认仅阻断新开仓，平仓/减仓与撤单不受影响。";
  if (approval.required === false) return `${environmentLabel(props.status?.environment)}：无需程序化实盘确认；确认记录仍会留痕。`;
  return `${environmentLabel(props.status?.environment)}：新开仓需要程序化实盘确认，未确认时仅阻断新开仓；平仓/减仓与撤单不受影响。`;
});

function _clearErrors(): void {
  localError.value = null;
  for (const key of Object.keys(fieldErrors) as Array<keyof TradeGuardConfig>) delete fieldErrors[key];
}

function resetFromStatus(): void {
  Object.assign(draft, configDraftFrom(configError.value));
  approvalApproved.value = props.status?.approval?.programmatic_approved ?? false;
  approvalReference.value = props.status?.approval?.reference ?? "";
  _clearErrors();
}

/** 每次打开都从当前生效配置/审批状态重建表单，不带上一次未保存的修改。 */
watch(
  () => props.show,
  (show) => {
    if (show) resetFromStatus();
  },
  { immediate: true },
);

function requestClose(): void {
  if (props.saving) return;
  emit("update:show", false);
}

function submit(): void {
  if (props.saving) return;
  _clearErrors();
  const result = validateTradeGuardConfig(draft);
  if (result.config === null) {
    Object.assign(fieldErrors, result.fieldErrors);
    localError.value = result.formError;
    return;
  }
  if (props.isAdmin) {
    const approvalError = validateTradeGuardApproval(approvalApproved.value, approvalReference.value);
    if (approvalError !== null) {
      localError.value = approvalError;
      return;
    }
  }
  emit("submit", {
    config: result.config,
    approval: props.isAdmin ? { approved: approvalApproved.value, reference: approvalReference.value.trim() } : null,
  });
}

function statusOf(key: keyof TradeGuardConfig): "error" | undefined {
  return fieldErrors[key] ? "error" : undefined;
}

function feedbackOf(key: keyof TradeGuardConfig): string | undefined {
  return fieldErrors[key];
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="交易保护设置"
    :style="{ width: 'var(--modal-w-md)', maxWidth: 'var(--modal-viewport-cap)' }"
    :mask-closable="!saving"
    :close-on-esc="!saving"
    :closable="!saving"
    data-testid="trade-guard-settings-modal"
    @update:show="(value: boolean) => (value ? emit('update:show', true) : requestClose())"
  >
    <div class="tg-settings">
      <div class="tg-settings-body">
        <div class="tg-settings-account">设置对象：{{ accountName }}</div>
        <div class="tg-settings-note">
          以下为可配置阈值，修改后立即生效：达到警告阈值会记录风险提示，达到拦截阈值会拒绝报单；撤单不会被拦截。不会自动改变保护模式。
        </div>

        <n-form label-placement="top" class="tg-settings-form">
          <template v-for="group in groups" :key="group.title">
            <div class="tg-section-title">{{ group.title }}</div>
            <n-form-item
              v-for="field in group.fields"
              :key="field.key"
              :label="field.label"
              :validation-status="statusOf(field.key)"
              :feedback="feedbackOf(field.key)"
            >
              <n-input-number
                v-model:value="draft[field.key]"
                :min="1"
                :precision="0"
                :step="1"
                :show-button="false"
                :disabled="saving"
                placeholder="请输入正整数"
                style="width: 100%"
                :data-testid="`tg-config-${field.key}`"
              />
            </n-form-item>
          </template>

          <template v-if="isAdmin">
            <div class="tg-section-title">程序化实盘确认（管理员）</div>
            <div class="tg-approval-hint" data-testid="tg-approval-hint">{{ approvalHint }}</div>
            <n-checkbox v-model:checked="approvalApproved" :disabled="saving" data-testid="tg-approval-approved"> 已确认程序化实盘 </n-checkbox>
            <n-form-item label="审批依据 / 编号" class="tg-approval-reference">
              <n-input
                v-model:value="approvalReference"
                :maxlength="200"
                :disabled="saving || !approvalApproved"
                placeholder="确认时必填，用于审计留痕"
                data-testid="tg-approval-reference"
              />
            </n-form-item>
          </template>
        </n-form>
      </div>

      <n-alert v-if="shownError" type="error" :bordered="false" class="tg-settings-error" data-testid="tg-settings-error">
        {{ shownError }}
      </n-alert>

      <div class="tg-modal-actions">
        <n-button :disabled="saving" data-testid="tg-settings-cancel" @click="requestClose">取消</n-button>
        <n-button type="primary" :loading="saving" data-testid="tg-settings-submit" @click="submit">保存设置</n-button>
      </div>
    </div>
  </n-modal>
</template>

<style scoped>
.tg-settings {
  display: flex;
  flex-direction: column;
  gap: 12px;
  font-size: 13px;
}
.tg-settings-body {
  max-height: calc(100vh - 300px);
  overflow-y: auto;
  padding-right: 4px;
}
.tg-settings-account {
  font-weight: 600;
  margin-bottom: 4px;
}
.tg-settings-note {
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
  margin-bottom: 8px;
}
.tg-section-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  margin: 12px 0 4px;
  padding-top: 8px;
  border-top: 1px solid var(--border);
}
.tg-settings-form :deep(.n-form-item) {
  margin-bottom: 4px;
}
.tg-approval-hint {
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-tertiary);
  margin-bottom: 8px;
}
.tg-approval-reference {
  margin-top: 8px;
}
.tg-settings-error {
  margin: 0;
}
.tg-modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
