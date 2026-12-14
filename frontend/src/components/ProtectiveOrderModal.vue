<script setup lang="ts">
/** 保护单创建弹窗（S-05）：只做表单，不内嵌 K 线（定稿）。
 *
 *  约束：
 *  - 不显示账号名（S-05）；每行一字段（V10），不走两列栅格；
 *  - 合约按品种分组下拉，只列当前账号有持仓的合约（无持仓禁建）；
 *  - 方向由持仓自动带出且只读；类型止损/止盈；触发价按 tick、数量整数；
 *  - OCO 成组：一次创建止损+止盈两条腿（前端生成 oco_group）；第二条失败时
 *    自动撤销第一条，避免留下半组；
 *  - 错误必须渲染在弹窗内（F-30/V20），文案经 lib/errors 翻译，不显示 API 原文。
 */
import { computed, reactive, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NCheckbox,
  NForm,
  NFormItem,
  NInputNumber,
  NModal,
  NSelect,
  NSpace,
  useMessage,
} from "naive-ui";
import { protectiveOrdersApi, type ProtectiveCreatePayload, type ProtectiveKind } from "../api/protective_orders";
import type { InstrumentItem } from "../api/market";
import type { Position } from "../api/types";
import { errorText } from "../lib/errors";
import { fmt, groupedInputText, parseGroupedInput } from "../lib/format";
import {
  alignToTick,
  buildContractOptions,
  newOcoGroup,
  positionSummaryFor,
  symbolOfContract,
  tickPrecision,
  validateProtectiveQuantity,
  validateTriggerPrice,
} from "../lib/protective";

const props = defineProps<{
  show: boolean;
  accountId: number | null;
  positions: Position[];
  instruments: InstrumentItem[];
  /** 品种详情页带入的品种（默认定位到该品种的第一个持仓合约）。 */
  defaultSymbol?: string | null;
  /** 预选合约（详情页当前合约）。 */
  defaultContract?: string | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  created: [];
}>();

const message = useMessage();
const saving = ref(false);
const error = ref<string | null>(null);
const priceError = ref<string | null>(null);
const stopPriceError = ref<string | null>(null);
const takePriceError = ref<string | null>(null);
const quantityError = ref<string | null>(null);

const form = reactive({
  contract: "",
  kind: "STOP_LOSS" as ProtectiveKind,
  oco: false,
  price: null as number | null,
  stopPrice: null as number | null,
  takePrice: null as number | null,
  quantity: 1 as number | null,
});

const kindOptions = [
  { label: "止损", value: "STOP_LOSS" },
  { label: "止盈", value: "TAKE_PROFIT" },
];

const contractOptions = computed(() =>
  buildContractOptions(props.positions ?? [], props.instruments ?? []),
);
const hasPosition = computed(() => contractOptions.value.length > 0);

const selected = computed(() => positionSummaryFor(props.positions ?? [], form.contract));
const positionDirection = computed<"LONG" | "SHORT">(() => selected.value?.direction ?? "LONG");
const tickSize = computed(() => {
  const symbol = selected.value?.symbol ?? symbolOfContract(form.contract);
  const instrument = props.instruments.find((item) => item.symbol === symbol);
  const value = Number(instrument?.tick_size ?? 0);
  return Number.isFinite(value) && value > 0 ? value : 0;
});
const pricePrecision = computed(() => tickPrecision(tickSize.value || 1));
const canSubmit = computed(
  () => !saving.value && hasPosition.value && props.accountId !== null && tickSize.value > 0,
);

function _resetForm() {
  error.value = null;
  priceError.value = null;
  stopPriceError.value = null;
  takePriceError.value = null;
  quantityError.value = null;
  form.kind = "STOP_LOSS";
  form.oco = false;
  form.price = null;
  form.stopPrice = null;
  form.takePrice = null;
  form.quantity = 1;
  const all = contractOptions.value.flatMap((group) => group.children);
  const preferred =
    (props.defaultContract
      ? all.find((option) => option.value === props.defaultContract)
      : undefined) ??
    (props.defaultSymbol
      ? all.find((option) => symbolOfContract(option.value) === props.defaultSymbol)
      : undefined) ??
    all[0];
  form.contract = preferred?.value ?? "";
  const summary = positionSummaryFor(props.positions ?? [], form.contract);
  if (summary && summary.quantity > 0) {
    form.quantity = Math.min(1, summary.quantity);
  }
}

watch(
  () => props.show,
  (show) => {
    if (show) _resetForm();
  },
);

watch(
  () => form.contract,
  () => {
    // 换合约后方向/均价/tick 全变，旧价格与数量不再有效
    priceError.value = null;
    stopPriceError.value = null;
    takePriceError.value = null;
    quantityError.value = null;
    form.price = null;
    form.stopPrice = null;
    form.takePrice = null;
    const summary = positionSummaryFor(props.positions ?? [], form.contract);
    form.quantity = summary && summary.quantity > 0 ? Math.min(1, summary.quantity) : 1;
  },
);

function _close() {
  if (saving.value) return;
  emit("update:show", false);
}

function _validateSingle(kind: ProtectiveKind, price: number | null): string | null {
  return validateTriggerPrice({
    direction: positionDirection.value,
    kind,
    price,
    avgPrice: selected.value?.avg_price ?? null,
    tickSize: tickSize.value,
  });
}

function _validate(): boolean {
  error.value = null;
  priceError.value = null;
  stopPriceError.value = null;
  takePriceError.value = null;
  quantityError.value = null;
  if (props.accountId === null) {
    error.value = "未激活交易账号，无法创建保护单";
    return false;
  }
  if (!selected.value) {
    error.value = "当前账号没有可建立保护单的持仓，请先开仓后重试";
    return false;
  }
  if (tickSize.value <= 0) {
    error.value = "合约元数据未加载，无法校验触发价；请刷新后重试";
    return false;
  }
  quantityError.value = validateProtectiveQuantity(form.quantity, selected.value.quantity);
  if (form.oco) {
    stopPriceError.value = _validateSingle("STOP_LOSS", form.stopPrice);
    takePriceError.value = _validateSingle("TAKE_PROFIT", form.takePrice);
  } else {
    priceError.value = _validateSingle(form.kind, form.price);
  }
  return (
    quantityError.value === null &&
    priceError.value === null &&
    stopPriceError.value === null &&
    takePriceError.value === null
  );
}

function _payload(
  kind: ProtectiveKind,
  price: number,
  ocoGroup: string | null,
): ProtectiveCreatePayload {
  const summary = selected.value;
  return {
    account_id: props.accountId as number,
    contract: form.contract,
    symbol: summary?.symbol ?? symbolOfContract(form.contract),
    position_direction: positionDirection.value,
    kind,
    trigger_price: String(alignToTick(price, tickSize.value)),
    quantity: String(form.quantity),
    oco_group: ocoGroup,
  };
}

async function submit() {
  if (saving.value) return;
  if (!_validate()) return;
  saving.value = true;
  const quantity = form.quantity as number;
  try {
    if (form.oco) {
      const group = newOcoGroup();
      let firstId: number | null = null;
      try {
        const first = await protectiveOrdersApi.create(
          _payload("STOP_LOSS", form.stopPrice as number, group),
        );
        firstId = first.id;
        await protectiveOrdersApi.create(
          _payload("TAKE_PROFIT", form.takePrice as number, group),
        );
      } catch (e) {
        let rolledBack = false;
        if (firstId !== null) {
          try {
            await protectiveOrdersApi.cancel(firstId);
            rolledBack = true;
          } catch {
            rolledBack = false;
          }
        }
        error.value = rolledBack
          ? `${errorText(e)}；本次已创建的首条保护单已撤销`
          : firstId !== null
            ? `${errorText(e)}；首条保护单可能仍生效，请到保护单页核对`
            : errorText(e);
        return;
      }
      message.success(`OCO 保护单已创建（${quantity} 手）`);
    } else {
      await protectiveOrdersApi.create(
        _payload(form.kind, form.price as number, null),
      );
      message.success("保护单已创建");
    }
    emit("created");
    emit("update:show", false);
  } catch (e) {
    error.value = errorText(e);
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="新建保护单"
    :style="{ width: 'var(--modal-w-md)', maxWidth: 'var(--modal-viewport-cap)' }"
    :mask-closable="!saving"
    :close-on-esc="!saving"
    :closable="!saving"
    @update:show="(value: boolean) => { if (!value) _close(); }"
  >
    <n-alert v-if="error" type="error" class="modal-alert" data-testid="protective-modal-error">
      {{ error }}
    </n-alert>
    <n-alert v-else-if="!hasPosition" type="warning" class="modal-alert" data-testid="protective-no-position">
      当前账号没有可建立保护单的持仓：保护单只能减少已有持仓，请先开仓。
    </n-alert>

    <n-form label-placement="top" size="small" :disabled="saving">
      <n-form-item label="合约" required>
        <n-select
          v-model:value="form.contract"
          :options="contractOptions"
          placeholder="选择有持仓的合约"
          data-testid="protective-contract"
        />
      </n-form-item>
      <n-form-item label="持仓方向（自动带出）">
        <span class="readonly-value num" data-testid="protective-direction">
          {{ selected ? (selected.direction === "LONG" ? "多头" : "空头") : "--" }}
        </span>
      </n-form-item>
      <n-form-item label="持仓（只读）">
        <span class="readonly-value num" data-testid="protective-position">
          <template v-if="selected">
            {{ fmt(selected.quantity, 0) }} 手
            <template v-if="selected.avg_price !== null"> @ 均价 {{ fmt(selected.avg_price) }}</template>
            <template v-else> · 均价不可用</template>
          </template>
          <template v-else>--</template>
        </span>
      </n-form-item>
      <n-form-item label="数量（手）" required :feedback="quantityError ?? undefined" :validation-status="quantityError ? 'error' : undefined">
        <n-input-number
          v-model:value="form.quantity"
          :min="1"
          :max="selected?.quantity ?? undefined"
          :precision="0"
          :step="1"
          style="width: 100%"
          data-testid="protective-quantity"
        />
      </n-form-item>
      <n-form-item label="OCO 成组">
        <n-checkbox v-model:checked="form.oco" data-testid="protective-oco">
          同时创建止损与止盈，任一触发后另一条自动失效
        </n-checkbox>
      </n-form-item>
      <template v-if="form.oco">
        <n-form-item
          label="止损价"
          required
          :feedback="stopPriceError ?? undefined"
          :validation-status="stopPriceError ? 'error' : undefined"
        >
          <n-input-number
            v-model:value="form.stopPrice"
            :min="0"
            :step="tickSize || 1"
            :precision="pricePrecision"
            :format="(value: number | null) => groupedInputText(value, pricePrecision)"
            :parse="parseGroupedInput"
            style="width: 100%"
            placeholder="按最小变动价位填写"
            data-testid="protective-stop-price"
          />
        </n-form-item>
        <n-form-item
          label="止盈价"
          required
          :feedback="takePriceError ?? undefined"
          :validation-status="takePriceError ? 'error' : undefined"
        >
          <n-input-number
            v-model:value="form.takePrice"
            :min="0"
            :step="tickSize || 1"
            :precision="pricePrecision"
            :format="(value: number | null) => groupedInputText(value, pricePrecision)"
            :parse="parseGroupedInput"
            style="width: 100%"
            placeholder="按最小变动价位填写"
            data-testid="protective-take-price"
          />
        </n-form-item>
      </template>
      <template v-else>
        <n-form-item label="类型" required>
          <n-select v-model:value="form.kind" :options="kindOptions" data-testid="protective-kind" />
        </n-form-item>
        <n-form-item
          label="触发价"
          required
          :feedback="priceError ?? undefined"
          :validation-status="priceError ? 'error' : undefined"
        >
          <n-input-number
            v-model:value="form.price"
            :min="0"
            :step="tickSize || 1"
            :precision="pricePrecision"
            :format="(value: number | null) => groupedInputText(value, pricePrecision)"
            :parse="parseGroupedInput"
            style="width: 100%"
            placeholder="按最小变动价位填写"
            data-testid="protective-price"
          />
        </n-form-item>
      </template>
      <div class="form-hint">
        触发价按最小变动价位对齐；多头止损需 ≤ 均价−1 个最小变动价位、止盈 ≥ 均价+1 个最小变动价位，空头反向。保护单只减仓。
      </div>
    </n-form>

    <template #footer>
      <n-space justify="end">
        <n-button :disabled="saving" @click="_close">取消</n-button>
        <n-button
          type="primary"
          :loading="saving"
          :disabled="!canSubmit"
          :title="hasPosition ? undefined : '当前账号没有可保护持仓，请先在行情页开仓'"
          data-testid="protective-submit"
          @click="submit"
        >
          创建
        </n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.modal-alert {
  margin-bottom: 12px;
}
.readonly-value {
  font-size: 13px;
  color: var(--text-primary);
}
.form-hint {
  margin-top: 4px;
  color: var(--text-tertiary);
  font-size: 11px;
  line-height: 1.6;
}
</style>
