<script setup lang="ts">
/** 新增成本版本表单弹窗。
 *
 *  职责：表单状态、前端校验（必填/非负/日期/保证金率区间/滑点互斥）与提交事件；
 *  API 调用留在页面（组件不直连 API）。后端仍做最终校验（409 重叠、422 不完整）。
 *  - 生效日必须晚于该品种最新版本日；
 *  - `source=EXCHANGE_DEFAULT` 默认口径必须显式提示；
 *  - 表单是结构化字段，禁止 JSON 文本域。
 */
import { computed, reactive, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NDatePicker,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
} from "naive-ui";
import type {
  CommissionMode,
  CostProfileCreatePayload,
  CostSource,
  SlippageMode,
} from "../../../api/cost_profiles";
import {
  MODE_OPTIONS,
  SLIPPAGE_OPTIONS,
  SOURCE_OPTIONS,
} from "../lib/costFormat";

interface FormState {
  symbol: string;
  effective_from: string;
  exchange: string;
  commission_mode: CommissionMode;
  source: CostSource;
  open_per_lot: string;
  open_rate: string;
  close_per_lot: string;
  close_rate: string;
  close_today_per_lot: string;
  close_today_rate: string;
  close_yesterday_per_lot: string;
  close_yesterday_rate: string;
  broker_per_lot_fee: string;
  broker_rate: string;
  min_commission_per_order: string;
  margin_exchange_rate: string;
  margin_broker_rate: string;
  margin_holiday_rate: string;
  margin_holiday_multiplier: string;
  slippage_mode: SlippageMode;
  slippage_value: string;
  note: string;
}

type NumericField =
  | "open_per_lot"
  | "open_rate"
  | "close_per_lot"
  | "close_rate"
  | "close_today_per_lot"
  | "close_today_rate"
  | "close_yesterday_per_lot"
  | "close_yesterday_rate"
  | "broker_per_lot_fee"
  | "broker_rate"
  | "min_commission_per_order"
  | "margin_broker_rate"
  | "margin_holiday_rate"
  | "margin_holiday_multiplier";

const props = defineProps<{
  show: boolean;
  /** 打开时预选的品种（点卡片“补录/新增版本”）。 */
  initialSymbol: string;
  /** 每次打开自增：强制重置表单（同一品种重复打开也要清空）。 */
  openKey: number;
  symbolOptions: { label: string; value: string }[];
  latestEffectiveFrom: (symbol: string) => string | null;
  exchangeFor: (symbol: string) => string;
  /** 页面提交失败的错误文案（弹窗内渲染）。 */
  serverError: string | null;
  saving: boolean;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  submit: [payload: CostProfileCreatePayload, symbol: string];
}>();

const show = computed({
  get: () => props.show,
  set: (value: boolean) => emit("update:show", value),
});

const fieldErrors = reactive<Record<string, string>>({});
const formError = ref<string | null>(null);
const form = reactive<FormState>(blankForm());

function blankForm(symbol = ""): FormState {
  return {
    symbol,
    effective_from: "",
    exchange: symbol ? props.exchangeFor(symbol) : "",
    commission_mode: "PER_LOT",
    source: "MANUAL",
    open_per_lot: "0",
    open_rate: "0",
    close_per_lot: "0",
    close_rate: "0",
    close_today_per_lot: "",
    close_today_rate: "",
    close_yesterday_per_lot: "",
    close_yesterday_rate: "",
    broker_per_lot_fee: "0.01",
    broker_rate: "",
    min_commission_per_order: "",
    margin_exchange_rate: "",
    margin_broker_rate: "",
    margin_holiday_rate: "",
    margin_holiday_multiplier: "",
    slippage_mode: "NONE",
    slippage_value: "0",
    note: "",
  };
}

function reset(): void {
  Object.assign(form, blankForm(props.initialSymbol));
  formError.value = null;
  clearFieldErrors();
}

watch(
  () => props.openKey,
  () => reset(),
  { immediate: true },
);

function onSymbolChange(value: string | null) {
  form.symbol = value ?? "";
  form.exchange = form.symbol ? props.exchangeFor(form.symbol) : "";
  delete fieldErrors.symbol;
  delete fieldErrors.exchange;
  delete fieldErrors.effective_from;
}

function onEffectiveFromChange(value: string | null) {
  form.effective_from = value ?? "";
  delete fieldErrors.effective_from;
}

function onModeChange(mode: CommissionMode) {
  form.commission_mode = mode;
  if (mode === "PER_LOT") {
    form.open_rate = "0";
    form.close_rate = "0";
    form.close_today_rate = form.close_today_rate === "" ? "" : "0";
    form.close_yesterday_rate = form.close_yesterday_rate === "" ? "" : "0";
  } else if (mode === "BY_NOTIONAL") {
    form.open_per_lot = "0";
    form.close_per_lot = "0";
    form.close_today_per_lot = form.close_today_per_lot === "" ? "" : "0";
    form.close_yesterday_per_lot = form.close_yesterday_per_lot === "" ? "" : "0";
  }
}

function onSlippageModeChange(mode: SlippageMode) {
  form.slippage_mode = mode;
  if (mode === "NONE") {
    form.slippage_value = "0";
  } else if (form.slippage_value.trim() === "0") {
    form.slippage_value = "";
  }
}

/* ---------------- 表单校验 ---------------- */

const DECIMAL_RE = /^\d+(\.\d+)?$/;

function validDate(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const [year, month, day] = value.split("-").map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  return (
    date.getUTCFullYear() === year &&
    date.getUTCMonth() === month - 1 &&
    date.getUTCDate() === day
  );
}

function dateKeyFromTs(ts: number): string {
  const date = new Date(ts);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** 生效日必须晚于该品种最新版本日（含当天都不允许覆盖/乱序）。 */
function isDateDisabled(ts: number): boolean {
  const latest = form.symbol ? props.latestEffectiveFrom(form.symbol) : null;
  if (latest === null) return false;
  return dateKeyFromTs(ts) <= latest;
}

function clearFieldErrors() {
  for (const key of Object.keys(fieldErrors)) delete fieldErrors[key];
}

function setFieldError(key: string, messageText: string) {
  if (!fieldErrors[key]) fieldErrors[key] = messageText;
}

function status(key: string): "error" | undefined {
  return fieldErrors[key] ? "error" : undefined;
}

function feedback(key: string): string | undefined {
  return fieldErrors[key];
}

const NON_NEGATIVE_FIELDS: { key: NumericField; label: string }[] = [
  { key: "open_per_lot", label: "开仓每手费" },
  { key: "open_rate", label: "开仓费率" },
  { key: "close_per_lot", label: "平仓每手费" },
  { key: "close_rate", label: "平仓费率" },
  { key: "close_today_per_lot", label: "平今每手费" },
  { key: "close_today_rate", label: "平今费率" },
  { key: "close_yesterday_per_lot", label: "平昨每手费" },
  { key: "close_yesterday_rate", label: "平昨费率" },
  { key: "broker_per_lot_fee", label: "券商每手加收" },
  { key: "broker_rate", label: "券商按额加收" },
  { key: "min_commission_per_order", label: "单笔最低手续费" },
  { key: "margin_broker_rate", label: "券商保证金率" },
  { key: "margin_holiday_rate", label: "节假日保证金率" },
  { key: "margin_holiday_multiplier", label: "节假日保证金倍数" },
];

function validateForm(): boolean {
  clearFieldErrors();
  const symbol = form.symbol.trim();
  if (!symbol) setFieldError("symbol", "请选择品种代码");
  if (!form.exchange.trim()) setFieldError("exchange", "未识别交易所，请重新选择品种");
  if (!form.effective_from.trim()) {
    setFieldError("effective_from", "请选择生效日");
  } else if (!validDate(form.effective_from)) {
    setFieldError("effective_from", "生效日格式应为 YYYY-MM-DD");
  } else {
    const latest = props.latestEffectiveFrom(symbol);
    if (latest !== null && form.effective_from <= latest) {
      setFieldError("effective_from", `生效日必须晚于 ${symbol} 最新版本 ${latest}（不允许覆盖/乱序）`);
    }
  }

  for (const field of NON_NEGATIVE_FIELDS) {
    const value = form[field.key].trim();
    if (value !== "" && !DECIMAL_RE.test(value)) {
      setFieldError(field.key, `${field.label}必须是非负数字`);
    }
  }

  const exchangeRate = Number(form.margin_exchange_rate);
  if (!form.margin_exchange_rate.trim()) {
    setFieldError("margin_exchange_rate", "请填写交易所保证金率（比例 0-1）");
  } else if (!(exchangeRate > 0 && exchangeRate <= 1)) {
    setFieldError(
      "margin_exchange_rate",
      "交易所保证金率必须在 (0, 1] 之间，例如 0.12 表示 12%",
    );
  }
  if (form.margin_broker_rate.trim() !== "" && !fieldErrors.margin_broker_rate) {
    const brokerRate = Number(form.margin_broker_rate);
    if (!(brokerRate > 0 && brokerRate <= 1)) {
      setFieldError("margin_broker_rate", "券商保证金率必须在 (0, 1] 之间");
    } else if (exchangeRate > 0 && brokerRate < exchangeRate) {
      setFieldError("margin_broker_rate", "券商保证金率不能低于交易所保证金率");
    }
  }
  if (form.margin_holiday_rate.trim() !== "" && !fieldErrors.margin_holiday_rate) {
    const holidayRate = Number(form.margin_holiday_rate);
    if (!(holidayRate > 0 && holidayRate <= 1)) {
      setFieldError("margin_holiday_rate", "节假日保证金率必须在 (0, 1] 之间");
    }
  }
  if (form.margin_holiday_multiplier.trim() !== "" && !fieldErrors.margin_holiday_multiplier) {
    if (Number(form.margin_holiday_multiplier) <= 0) {
      setFieldError("margin_holiday_multiplier", "节假日保证金倍数必须大于 0");
    }
  }

  if (form.slippage_mode === "NONE") {
    if (form.slippage_value.trim() !== "" && Number(form.slippage_value) !== 0) {
      setFieldError("slippage_value", "滑点为“无”时数值必须为 0");
    }
  } else if (form.slippage_mode === "TICKS") {
    if (!/^\d+$/.test(form.slippage_value.trim()) || Number(form.slippage_value) <= 0) {
      setFieldError("slippage_value", "按跳滑点必须填写大于 0 的整数");
    }
  } else if (
    !DECIMAL_RE.test(form.slippage_value.trim()) ||
    Number(form.slippage_value) <= 0
  ) {
    setFieldError("slippage_value", "按 bps 滑点必须填写大于 0 的数值");
  }

  const first = Object.values(fieldErrors)[0] ?? null;
  formError.value = first;
  return first === null;
}

function buildPayload(): CostProfileCreatePayload {
  const payload: CostProfileCreatePayload = {
    effective_from: form.effective_from.trim(),
    exchange: form.exchange.trim(),
    commission_mode: form.commission_mode,
    margin_exchange_rate: form.margin_exchange_rate.trim(),
    source: form.source,
    slippage_mode: form.slippage_mode,
    slippage_value: form.slippage_mode === "NONE" ? "0" : form.slippage_value.trim(),
  };
  for (const field of NON_NEGATIVE_FIELDS) {
    const value = form[field.key].trim();
    if (value !== "") payload[field.key] = value;
  }
  if (form.note.trim() !== "") payload.note = form.note.trim();
  return payload;
}

function submit() {
  // F-107：按钮 disabled 之外还要 in-flight guard + 提交前复核。
  if (props.saving) return;
  formError.value = null;
  if (!validateForm()) return;
  emit("submit", buildPayload(), form.symbol.trim());
}

function requestClose() {
  if (props.saving) return;
  show.value = false;
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="新增成本版本"
    :style="{ width: 'var(--modal-w-lg)', maxWidth: 'var(--modal-viewport-cap)' }"
    :content-style="{ maxHeight: 'calc(100vh - 220px)', overflowY: 'auto' }"
    :mask-closable="false"
    :close-on-esc="!saving"
    :closable="!saving"
    data-testid="cost-create-modal"
    @update:show="(value: boolean) => (value ? (show = true) : requestClose())"
  >
    <n-alert type="info" :bordered="false" class="form-alert" data-testid="cost-form-default">
      默认口径：交易所标准 + 0.01 元/手、保证金交易所标准（券商加收留空）、滑点 0。
      新版本生效日必须晚于该品种现有最新版本。
    </n-alert>
    <n-alert
      v-if="serverError || formError"
      type="error"
      class="form-alert"
      data-testid="cost-form-error"
    >
      {{ serverError || formError }}
    </n-alert>

    <n-form class="cost-form" label-placement="top">
      <div class="form-section-title">品种与生效日</div>
      <n-form-item
        label="品种"
        required
        :validation-status="status('symbol')"
        :feedback="feedback('symbol')"
      >
        <n-select
          :value="form.symbol || null"
          :options="symbolOptions"
          filterable
          placeholder="搜索并选择品种"
          data-testid="cost-symbol"
          @update:value="onSymbolChange"
        />
      </n-form-item>
      <n-form-item
        label="生效日"
        required
        :validation-status="status('effective_from')"
        :feedback="feedback('effective_from')"
      >
        <n-date-picker
          :formatted-value="form.effective_from || null"
          type="date"
          value-format="yyyy-MM-dd"
          placeholder="选择生效日（须晚于最新版本日）"
          :is-date-disabled="isDateDisabled"
          style="width: 100%"
          data-testid="cost-effective-from"
          @update:formatted-value="onEffectiveFromChange"
        />
      </n-form-item>
      <n-form-item
        label="交易所（随品种自动带出）"
        required
        :validation-status="status('exchange')"
        :feedback="feedback('exchange')"
      >
        <n-input
          :value="form.exchange"
          disabled
          placeholder="选择品种后自动带出"
          data-testid="cost-exchange"
        />
      </n-form-item>
      <n-form-item label="手续费模式" required>
        <n-select
          :value="form.commission_mode"
          :options="MODE_OPTIONS"
          data-testid="cost-commission-mode"
          @update:value="onModeChange"
        />
      </n-form-item>
      <n-form-item label="费率来源" required>
        <n-select
          v-model:value="form.source"
          :options="SOURCE_OPTIONS"
          data-testid="cost-source"
        />
      </n-form-item>

      <div class="form-section-title">手续费</div>
      <n-form-item
        label="开仓每手费（元/手）"
        :validation-status="status('open_per_lot')"
        :feedback="feedback('open_per_lot')"
      >
        <n-input
          v-if="form.commission_mode !== 'BY_NOTIONAL'"
          v-model:value="form.open_per_lot"
          data-testid="cost-open-per-lot"
        />
        <span v-else class="field-off">按成交额模式不使用</span>
      </n-form-item>
      <n-form-item
        label="开仓费率（成交额比例，0.0001 = 0.01%）"
        :validation-status="status('open_rate')"
        :feedback="feedback('open_rate')"
      >
        <n-input
          v-if="form.commission_mode !== 'PER_LOT'"
          v-model:value="form.open_rate"
          data-testid="cost-open-rate"
        />
        <span v-else class="field-off">按手模式不使用</span>
      </n-form-item>
      <n-form-item
        label="平仓每手费（元/手）"
        :validation-status="status('close_per_lot')"
        :feedback="feedback('close_per_lot')"
      >
        <n-input
          v-if="form.commission_mode !== 'BY_NOTIONAL'"
          v-model:value="form.close_per_lot"
          data-testid="cost-close-per-lot"
        />
        <span v-else class="field-off">按成交额模式不使用</span>
      </n-form-item>
      <n-form-item
        label="平仓费率（成交额比例）"
        :validation-status="status('close_rate')"
        :feedback="feedback('close_rate')"
      >
        <n-input
          v-if="form.commission_mode !== 'PER_LOT'"
          v-model:value="form.close_rate"
          data-testid="cost-close-rate"
        />
        <span v-else class="field-off">按手模式不使用</span>
      </n-form-item>
      <n-form-item
        label="平今每手费（元/手）"
        :validation-status="status('close_today_per_lot')"
        :feedback="feedback('close_today_per_lot')"
      >
        <n-input
          v-if="form.commission_mode !== 'BY_NOTIONAL'"
          v-model:value="form.close_today_per_lot"
          placeholder="留空 = 该桶未配置（fail-closed）"
          data-testid="cost-close-today-per-lot"
        />
        <span v-else class="field-off">按成交额模式不使用</span>
      </n-form-item>
      <n-form-item
        label="平今费率（成交额比例）"
        :validation-status="status('close_today_rate')"
        :feedback="feedback('close_today_rate')"
      >
        <n-input
          v-if="form.commission_mode !== 'PER_LOT'"
          v-model:value="form.close_today_rate"
          placeholder="留空 = 该桶未配置（fail-closed）"
          data-testid="cost-close-today-rate"
        />
        <span v-else class="field-off">按手模式不使用</span>
      </n-form-item>
      <n-form-item
        label="平昨每手费（元/手）"
        :validation-status="status('close_yesterday_per_lot')"
        :feedback="feedback('close_yesterday_per_lot')"
      >
        <n-input
          v-if="form.commission_mode !== 'BY_NOTIONAL'"
          v-model:value="form.close_yesterday_per_lot"
          placeholder="留空 = 该桶未配置（fail-closed）"
          data-testid="cost-close-yesterday-per-lot"
        />
        <span v-else class="field-off">按成交额模式不使用</span>
      </n-form-item>
      <n-form-item
        label="平昨费率（成交额比例）"
        :validation-status="status('close_yesterday_rate')"
        :feedback="feedback('close_yesterday_rate')"
      >
        <n-input
          v-if="form.commission_mode !== 'PER_LOT'"
          v-model:value="form.close_yesterday_rate"
          placeholder="留空 = 该桶未配置（fail-closed）"
          data-testid="cost-close-yesterday-rate"
        />
        <span v-else class="field-off">按手模式不使用</span>
      </n-form-item>
      <n-form-item
        label="券商每手加收（元/手）"
        :validation-status="status('broker_per_lot_fee')"
        :feedback="feedback('broker_per_lot_fee')"
      >
        <n-input v-model:value="form.broker_per_lot_fee" data-testid="cost-broker-per-lot-fee" />
      </n-form-item>
      <n-form-item
        label="券商按额加收（比例）"
        :validation-status="status('broker_rate')"
        :feedback="feedback('broker_rate')"
      >
        <n-input
          v-model:value="form.broker_rate"
          placeholder="留空 = 0"
          data-testid="cost-broker-rate"
        />
      </n-form-item>
      <n-form-item
        label="单笔最低手续费（元）"
        :validation-status="status('min_commission_per_order')"
        :feedback="feedback('min_commission_per_order')"
      >
        <n-input
          v-model:value="form.min_commission_per_order"
          placeholder="留空 = 0"
          data-testid="cost-min-commission"
        />
      </n-form-item>

      <div class="form-section-title">保证金与滑点</div>
      <n-form-item
        label="交易所保证金率（比例 0-1）"
        required
        :validation-status="status('margin_exchange_rate')"
        :feedback="feedback('margin_exchange_rate')"
      >
        <n-input
          v-model:value="form.margin_exchange_rate"
          placeholder="如 0.12 = 12%"
          data-testid="cost-margin-exchange-rate"
        />
      </n-form-item>
      <n-form-item
        label="券商保证金率（比例 0-1）"
        :validation-status="status('margin_broker_rate')"
        :feedback="feedback('margin_broker_rate')"
      >
        <n-input
          v-model:value="form.margin_broker_rate"
          placeholder="留空 = 不加收"
          data-testid="cost-margin-broker-rate"
        />
      </n-form-item>
      <n-form-item
        label="节假日保证金率（比例 0-1）"
        :validation-status="status('margin_holiday_rate')"
        :feedback="feedback('margin_holiday_rate')"
      >
        <n-input
          v-model:value="form.margin_holiday_rate"
          placeholder="留空 = 按交易所普通日"
          data-testid="cost-margin-holiday-rate"
        />
      </n-form-item>
      <n-form-item
        label="节假日保证金倍数"
        :validation-status="status('margin_holiday_multiplier')"
        :feedback="feedback('margin_holiday_multiplier')"
      >
        <n-input
          v-model:value="form.margin_holiday_multiplier"
          placeholder="留空 = 1"
          data-testid="cost-margin-holiday-multiplier"
        />
      </n-form-item>
      <n-form-item
        label="滑点模式"
        :validation-status="status('slippage_value')"
        :feedback="feedback('slippage_value')"
      >
        <n-select
          :value="form.slippage_mode"
          :options="SLIPPAGE_OPTIONS"
          data-testid="cost-slippage-mode"
          @update:value="onSlippageModeChange"
        />
      </n-form-item>
      <n-form-item label="滑点数值">
        <n-input
          v-model:value="form.slippage_value"
          :disabled="form.slippage_mode === 'NONE'"
          data-testid="cost-slippage-value"
        />
      </n-form-item>

      <div class="form-section-title">备注</div>
      <n-form-item label="说明（来源公告/校准依据）">
        <n-input
          v-model:value="form.note"
          type="textarea"
          :autosize="{ minRows: 2, maxRows: 4 }"
          placeholder="记录费率来源、公告链接或待校准项；不写 JSON"
          data-testid="cost-note"
        />
      </n-form-item>
    </n-form>

    <template #footer>
      <n-space justify="end">
        <n-button :disabled="saving" data-testid="cost-cancel" @click="requestClose">
          取消
        </n-button>
        <n-button
          type="primary"
          :loading="saving"
          data-testid="cost-submit"
          @click="submit"
        >
          保存新版本
        </n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.form-alert {
  margin-bottom: 12px;
}
.cost-form {
  max-width: var(--modal-w-md);
}
.form-section-title {
  margin: 4px 0 8px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  border-left: 3px solid var(--accent);
  padding-left: 8px;
}
.field-off {
  display: block;
  padding: 7px 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
</style>
