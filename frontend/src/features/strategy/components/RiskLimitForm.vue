<script setup lang="ts">
/** R-10 保证金风控表单（策略详情右栏，`docs/features/system-trading.md`「R-10 策略级保证金风控」）。
 *
 *  - 百分比输入：0.01%–100%、步长 1%、最多 2 位小数；
 *  - 每项可单独关闭；关闭后由详情页提交 `null`（= 显式关闭该上限）；
 *  - 运行中实例 `risk_editable=false` 时只读，并提示先停止实例；
 *  - 后端拒绝的文案由详情页传入 `error`，本组件只负责展示，不回显 API 原文。
 */
import { computed } from "vue";
import { NAlert, NInputNumber, NSwitch } from "naive-ui";
import {
  decimalToPercent,
  DEFAULT_SYMBOL_MARGIN_PCT,
  DEFAULT_TOTAL_MARGIN_PCT,
  RISK_MAX_PERCENT,
  RISK_MIN_PERCENT,
  RISK_PERCENT_PRECISION,
  RISK_STEP_PERCENT,
  type RiskFormValue,
} from "../../../lib/risk_limits";

const props = defineProps<{
  form: RiskFormValue;
  editable: boolean;
  /** `version` = 当前版本显式配置；`default` = 版本未配置、使用默认值。 */
  source?: "version" | "default" | null;
  /** 保存失败/校验错误的用户文案（已在详情页做中文映射）。 */
  error?: string | null;
}>();

const emit = defineEmits<{
  (event: "update:form", value: RiskFormValue): void;
}>();

const sourceText = computed(() => {
  if (props.source === "version") return "当前版本配置";
  if (props.source === "default") return "默认值（版本未配置）";
  return "";
});

const defaultText = computed(() => {
  const symbol = decimalToPercent(DEFAULT_SYMBOL_MARGIN_PCT);
  const total = decimalToPercent(DEFAULT_TOTAL_MARGIN_PCT);
  return `默认 ${symbol}% / ${total}%`;
});

function patch(partial: Partial<RiskFormValue>) {
  emit("update:form", { ...props.form, ...partial });
}

function setSymbolPercent(value: number | null) {
  patch({ symbolPercent: value });
}

function setTotalPercent(value: number | null) {
  patch({ totalPercent: value });
}
</script>

<template>
  <div class="risk-form" data-testid="risk-limit-form">
    <div class="risk-head">
      <span class="risk-title">保证金风控</span>
      <span v-if="sourceText" class="risk-source">{{ sourceText }}</span>
    </div>
    <p class="risk-desc">
      上限为占实例资金切片的保证金比例；两项可单独关闭，关闭后该维度不限制。保证金率为估算值。
    </p>

    <n-alert
      v-if="!editable"
      type="warning"
      :bordered="false"
      class="risk-alert"
      data-testid="risk-readonly"
    >
      该策略存在运行中实例，风控配置只读；停止实例后可修改。
    </n-alert>
    <n-alert
      v-if="error"
      type="error"
      :bordered="false"
      class="risk-alert"
      data-testid="risk-error"
    >
      {{ error }}
    </n-alert>

    <div class="risk-row">
      <div class="risk-row-head">
        <span class="risk-label">单品种保证金占比</span>
        <n-switch
          :value="form.symbolEnabled"
          :disabled="!editable"
          size="small"
          data-testid="risk-symbol-enabled"
          @update:value="(value: boolean) => patch({ symbolEnabled: value })"
        />
      </div>
      <div class="risk-input">
        <n-input-number
          :value="form.symbolPercent"
          :disabled="!editable || !form.symbolEnabled"
          :min="RISK_MIN_PERCENT"
          :max="RISK_MAX_PERCENT"
          :step="RISK_STEP_PERCENT"
          :precision="RISK_PERCENT_PRECISION"
          size="small"
          data-testid="risk-symbol-percent"
          @update:value="setSymbolPercent"
        />
        <span class="risk-unit">%</span>
      </div>
      <span v-if="!form.symbolEnabled" class="risk-off">已关闭（保存为 null）</span>
    </div>

    <div class="risk-row">
      <div class="risk-row-head">
        <span class="risk-label">策略总保证金占比</span>
        <n-switch
          :value="form.totalEnabled"
          :disabled="!editable"
          size="small"
          data-testid="risk-total-enabled"
          @update:value="(value: boolean) => patch({ totalEnabled: value })"
        />
      </div>
      <div class="risk-input">
        <n-input-number
          :value="form.totalPercent"
          :disabled="!editable || !form.totalEnabled"
          :min="RISK_MIN_PERCENT"
          :max="RISK_MAX_PERCENT"
          :step="RISK_STEP_PERCENT"
          :precision="RISK_PERCENT_PRECISION"
          size="small"
          data-testid="risk-total-percent"
          @update:value="setTotalPercent"
        />
        <span class="risk-unit">%</span>
      </div>
      <span v-if="!form.totalEnabled" class="risk-off">已关闭（保存为 null）</span>
    </div>

    <p class="risk-foot">{{ defaultText }}；范围 0.01%–100%，步长 1%。</p>
  </div>
</template>

<style scoped>
.risk-form {
  font-size: 12px;
}
.risk-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.risk-title {
  font-size: 13px;
  font-weight: 600;
}
.risk-source {
  font-size: 11px;
  color: var(--text-tertiary);
}
.risk-desc {
  margin: 6px 0 10px;
  color: var(--text-tertiary);
  line-height: 1.5;
}
.risk-alert {
  margin-bottom: 8px;
}
.risk-row {
  padding: 8px 0;
  border-top: 1px solid var(--border);
}
.risk-row-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.risk-label {
  color: var(--text-secondary);
}
.risk-input {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
}
.risk-input :deep(.n-input-number) {
  width: 130px;
}
.risk-unit {
  color: var(--text-tertiary);
}
.risk-off {
  display: inline-block;
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.risk-foot {
  margin: 8px 0 0;
  font-size: 11px;
  color: var(--text-tertiary);
  line-height: 1.5;
}
</style>
