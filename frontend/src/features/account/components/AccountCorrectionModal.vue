<script setup lang="ts">
/** 管理员纠正账号环境弹窗（环境不可变）。
 *
 *  - 仅 admin 入口；页面 guard + 后端 403 兜底；
 *  - 有绑定实例时后端 409，错误渲染在弹窗内；
 *  - 纠正不会迁移持仓/挂单，也不会重启实例。
 */
import { reactive, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
} from "naive-ui";
import type { EnvironmentCorrection, TradeAccountView } from "../../../api/accounts";
import { environmentLabel, normalizeEnvironment } from "../../../lib/accountEnvironment";

const props = defineProps<{
  show: boolean;
  target: TradeAccountView | null;
  /** 每次打开自增：按目标账号当前环境重置表单。 */
  openKey: number;
  correcting: boolean;
  error: string | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  submit: [environment: EnvironmentCorrection, reason: string];
  close: [];
}>();

const form = reactive<{ environment: EnvironmentCorrection; reason: string }>({
  environment: "SIM",
  reason: "",
});
const localError = ref<string | null>(null);

const correctionOptions: Array<{ label: string; value: EnvironmentCorrection }> = [
  { label: "仿真（SimNow/TTS 等）", value: "SIM" },
  { label: "实盘（真实资金）", value: "LIVE" },
];

watch(
  () => props.openKey,
  () => {
    const current = normalizeEnvironment(props.target?.environment);
    form.environment = current === "LIVE" ? "LIVE" : "SIM";
    form.reason = "";
    localError.value = null;
  },
  { immediate: true },
);

function onCorrectionEnvironmentChange(value: string | number | null): void {
  const env = normalizeEnvironment(value);
  form.environment = env === "LIVE" ? "LIVE" : "SIM";
}

function requestClose(): void {
  emit("close");
  emit("update:show", false);
}

function submit(): void {
  if (props.correcting) return;
  if (!form.reason.trim()) {
    localError.value = "请填写纠正原因";
    return;
  }
  localError.value = null;
  emit("submit", form.environment, form.reason.trim());
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="纠正账号环境"
    style="width: var(--modal-w-md); max-width: var(--modal-viewport-cap)"
    data-testid="account-correct-modal"
    @update:show="(value: boolean) => (value ? emit('update:show', true) : requestClose())"
  >
    <n-space vertical :size="12">
      <n-alert
        v-if="error || localError"
        type="error"
        :bordered="false"
        data-testid="account-correct-error"
      >
        {{ error || localError }}
      </n-alert>
      <span>
        账号：<b>{{ target?.name }}</b>
        （当前：{{ environmentLabel(target?.environment) }}）
      </span>
      <n-alert type="warning" :bordered="false">
        环境创建后不可修改。仅管理员可在账号无任何绑定实例时纠正；有绑定实例会被拒绝。纠正不会迁移持仓/挂单，也不会重启实例。
      </n-alert>
      <n-form-item label="纠正后的环境" :show-feedback="false">
        <n-select
          :value="form.environment"
          :options="correctionOptions"
          data-testid="account-correct-env-select"
          @update:value="onCorrectionEnvironmentChange"
        />
      </n-form-item>
      <n-form-item label="纠正原因（必填）" :show-feedback="false">
        <n-input
          v-model:value="form.reason"
          type="textarea"
          :autosize="{ minRows: 2, maxRows: 4 }"
          placeholder="例如：创建时误选仿真，实际为实盘柜台"
          data-testid="account-correct-reason"
        />
      </n-form-item>
    </n-space>
    <template #footer>
      <n-space justify="end">
        <n-button size="small" data-testid="account-correct-cancel" @click="requestClose">
          取消
        </n-button>
        <n-button
          size="small"
          type="warning"
          :loading="correcting"
          data-testid="account-correct-submit"
          @click="submit"
        >
          确认纠正
        </n-button>
      </n-space>
    </template>
  </n-modal>
</template>
