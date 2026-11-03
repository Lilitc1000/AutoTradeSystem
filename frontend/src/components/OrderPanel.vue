<script setup lang="ts">
/** 下单面板（P1）：对价/挂价/市价/最新价 + 数量器 + 买多/卖空/平仓。
 *  价型解析与 payload 构造在 lib/order.ts（纯函数，单测覆盖）。
 *  平仓走后端自动拆分（先开先平）——UI 不暴露今夕概念。
 */
import { computed, ref, watch } from "vue";
import { NAlert, NButton, NCard, NDialog, NInputNumber, NTag } from "naive-ui";
import type { QuoteSnapshot } from "../api/market";
import type { Position } from "../api/types";
import { placeManualOrder } from "../api/manual_order";
import {
  PRICE_TYPE_LABELS,
  buildOrderPayload,
  closeableOf,
  fmt,
  resolveOpponentPrice,
  topOfBook,
  validateOrder,
  type OrderAction,
  type PriceType,
} from "../lib/order";

const props = defineProps<{
  contract: string;
  quote: QuoteSnapshot | null;
  positions: Position[];
  /** 紧凑模式（详情页侧栏） */
  compact?: boolean;
}>();

const priceType = ref<PriceType>("OPPONENT");
const quantity = ref(1);
const submitting = ref(false);
const errorMsg = ref<string | null>(null);
const resultMsg = ref<string | null>(null);
const pending = ref<{ action: OrderAction; summary: string } | null>(null);

const priceTypes: PriceType[] = ["OPPONENT", "LIMIT", "MARKET", "LAST"];

const topBook = computed(() => topOfBook(props.quote));
const lastPrice = computed(() => (props.quote ? Number(props.quote.last) : null));

const manualPrice = ref<number | null>(null);
const stopLossPrice = ref<number | null>(null);
const takeProfitPrice = ref<number | null>(null);
const trailingTicks = ref<number | null>(null);
watch(
  () => [props.contract, lastPrice.value] as const,
  () => {
    manualPrice.value = lastPrice.value;
  },
  { immediate: true },
);

const closeable = computed(() => closeableOf(props.positions, props.contract));
const closeableTotal = computed(() => closeable.value.long + closeable.value.short);

/** 当前价型下将发出的价格（展示用）。 */
const displayPrice = computed(() => {
  switch (priceType.value) {
    case "OPPONENT":
      return resolveOpponentPrice(props.quote, true); // 展示卖一（买多视角）
    case "LIMIT":
      return manualPrice.value;
    case "LAST":
      return lastPrice.value;
    default:
      return null; // 市价
  }
});

function _summary(action: OrderAction): string {
  const actionLabel = action === "OPEN_LONG" ? "买多" : action === "OPEN_SHORT" ? "卖空" : "平仓";
  const price =
    priceType.value === "MARKET"
      ? "市价（对手价追单）"
      : displayPrice.value !== null
        ? fmt(displayPrice.value)
        : "--";
  return `${props.contract} ${actionLabel} ${quantity.value} 手 @ ${price}（${PRICE_TYPE_LABELS[priceType.value]}）`;
}

function _submit(action: OrderAction) {
  const validation = validateOrder({
    action,
    quantity: quantity.value,
    priceType: priceType.value,
    manualPrice: manualPrice.value,
    quote: props.quote,
    positions: props.positions,
    contract: props.contract,
  });
  if (validation) {
    errorMsg.value = validation;
    return;
  }
  errorMsg.value = null;
  pending.value = { action, summary: _summary(action) };
}

async function _confirm() {
  if (!pending.value) return;
  submitting.value = true;
  errorMsg.value = null;
  try {
    const payload = buildOrderPayload({
      contract: props.contract,
      action: pending.value.action,
      priceType: priceType.value,
      quote: props.quote,
      manualPrice: manualPrice.value,
      quantity: quantity.value,
      stopLossPrice: stopLossPrice.value,
      takeProfitPrice: takeProfitPrice.value,
      trailingTicks: trailingTicks.value,
    });
    const result = await placeManualOrder(payload);
    const plans = (result.plans as { offset: string; quantity: string }[] | undefined) ?? [];
    resultMsg.value = plans.length > 1
      ? `已拆单提交：${plans.map((p) => `${p.offset}×${p.quantity}`).join(" + ")}`
      : "已提交，执行结果见成交回流";
  } catch (e) {
    errorMsg.value = e instanceof Error ? e.message : String(e);
  } finally {
    submitting.value = false;
    pending.value = null;
  }
}

function _adjust(delta: number) {
  quantity.value = Math.max(1, quantity.value + delta);
}
</script>

<template>
  <n-card :title="compact ? undefined : '下单面板'" size="small" class="order-panel">
    <template v-if="!compact" #header-extra>
      <n-tag size="small" :bordered="false" type="info">人工优先 · 不经策略风控</n-tag>
    </template>

    <n-alert v-if="errorMsg" type="error" :title="errorMsg" style="margin-bottom: 10px" />
    <n-alert v-if="resultMsg" type="success" :title="resultMsg" style="margin-bottom: 10px" />

    <div class="op-contract">
      <span class="op-contract-code num">{{ contract }}</span>
      <span class="op-contract-quote num" v-if="quote">
        最新 <b :class="Number(quote.change_pct ?? 0) > 0 ? 'text-up' : Number(quote.change_pct ?? 0) < 0 ? 'text-down' : 'text-flat'">{{ fmt(quote.last) }}</b>
        <span :class="Number(quote.change_pct ?? 0) > 0 ? 'text-up' : Number(quote.change_pct ?? 0) < 0 ? 'text-down' : 'text-flat'">
          {{ quote.change_pct !== null && quote.change_pct !== undefined ? `${Number(quote.change_pct) > 0 ? "+" : ""}${Number(quote.change_pct).toFixed(2)}%` : "" }}
        </span>
      </span>
      <span v-else class="text-tertiary">暂无行情</span>
    </div>

    <div class="op-label">价格类型</div>
    <div class="op-pricetypes">
      <button
        v-for="pt in priceTypes"
        :key="pt"
        class="op-pt"
        :class="{ active: priceType === pt }"
        @click="priceType = pt"
      >
        {{ PRICE_TYPE_LABELS[pt] }}
      </button>
    </div>

    <div class="op-label">
      委托价
      <span class="op-askbid num" v-if="topBook.bid !== null || topBook.ask !== null">
        买一 {{ fmt(topBook.bid) }} / 卖一 {{ fmt(topBook.ask) }}
      </span>
    </div>
    <n-input-number
      v-if="priceType === 'LIMIT'"
      v-model:value="manualPrice"
      :min="0"
      :step="1"
      size="small"
      style="width: 100%"
    />
    <div v-else class="op-price-display num">
      {{ priceType === "MARKET" ? "市价（出口按对手价转换）" : displayPrice !== null ? fmt(displayPrice) : "--" }}
    </div>

    <div class="op-label">止损价（可选）</div>
    <n-input-number v-model:value="stopLossPrice" :min="0" :step="1" size="small" style="width: 100%" placeholder="不设置止损" />
    <div class="op-label">止盈价（可选）</div>
    <n-input-number v-model:value="takeProfitPrice" :min="0" :step="1" size="small" style="width: 100%" placeholder="不设置止盈" />
    <div class="op-label">移动止损（tick，可选）</div>
    <n-input-number v-model:value="trailingTicks" :min="0" :step="1" size="small" style="width: 100%" placeholder="例如 10；需先设置初始止损" />

    <div class="op-label">
      数量（手）
      <span class="op-closeable" v-if="closeableTotal > 0">可平：多 {{ closeable.long }} / 空 {{ closeable.short }}</span>
    </div>
    <div class="op-qty">
      <n-button size="small" @click="_adjust(-1)" :disabled="quantity <= 1">−</n-button>
      <n-input-number v-model:value="quantity" :min="1" :max="1000" size="small" style="flex: 1" />
      <n-button size="small" @click="_adjust(1)">+</n-button>
      <n-button v-for="q in [5, 10]" :key="q" size="small" @click="quantity = q">{{ q }}</n-button>
    </div>

    <div class="op-actions">
      <button class="op-btn op-buy" :disabled="submitting" @click="_submit('OPEN_LONG')">买多</button>
      <button class="op-btn op-sell" :disabled="submitting" @click="_submit('OPEN_SHORT')">卖空</button>
      <button
        class="op-btn op-close"
        :disabled="submitting || closeableTotal <= 0"
        :title="closeableTotal <= 0 ? '无可平持仓' : '先开先平（SHFE 自动拆平今/平昨）'"
        @click="_submit('CLOSE')"
      >
        平仓
      </button>
    </div>

    <n-dialog
      v-if="pending"
      :show="!!pending"
      preset="dialog"
      title="下单确认"
      :content="pending.summary"
      positive-text="确认提交"
      negative-text="取消"
      @positive-click="_confirm"
      @negative-click="pending = null"
      @close="pending = null"
    />
  </n-card>
</template>

<style scoped>
.order-panel {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.op-contract {
  display: flex;
  align-items: baseline;
  gap: 10px;
  margin-bottom: 12px;
}
.op-contract-code {
  font-size: 15px;
  font-weight: 600;
}
.op-contract-quote {
  font-size: 12px;
  color: var(--text-secondary);
}
.op-label {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-secondary);
  margin: 10px 0 4px;
}
.op-askbid,
.op-closeable {
  color: var(--text-tertiary);
}
.op-pricetypes {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 4px;
}
.op-pt {
  padding: 5px 0;
  font-size: 12px;
  background: var(--bg-surface-2);
  color: var(--text-secondary);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: var(--transition);
}
.op-pt:hover {
  border-color: var(--accent);
}
.op-pt.active {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}
.op-price-display {
  padding: 5px 11px;
  font-size: 13px;
  background: var(--bg-surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  color: var(--text-primary);
}
.op-qty {
  display: flex;
  gap: 4px;
}
.op-actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
  margin-top: 14px;
}
.op-btn {
  padding: 9px 0;
  font-size: 14px;
  font-weight: 600;
  border: none;
  border-radius: var(--radius-md);
  cursor: pointer;
  color: #fff;
  transition: var(--transition);
}
.op-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.op-buy {
  background: var(--up);
}
.op-sell {
  background: var(--down);
}
.op-close {
  grid-column: span 2;
  background: var(--bg-surface-2);
  color: var(--text-primary);
  border: 1px solid var(--border-strong);
}
</style>
