<script setup lang="ts">
/** 下单面板（P1）：对价/挂价/市价/最新价 + 数量器 + 买多/卖空/平多/平空。
 *  价型解析与 payload 构造在 lib/order.ts（纯函数，单测覆盖）。
 *  平仓走后端自动拆分（先开先平）——UI 不暴露今夕概念；
 *  平多/平空是两条独立路径；仅 BROKER 权威快照时按对应方向可平量禁用与限量（F-01/W3-05）。
 */
import { computed, ref, watch } from "vue";
import { NAlert, NButton, NCard, NDialog, NInputNumber, NTag } from "naive-ui";
import ErrorNotice from "./ErrorNotice.vue";
import SourceBadge from "./SourceBadge.vue";
import type { QuoteSnapshot } from "../api/market";
import type { Position } from "../api/types";
import { placeManualOrder } from "../api/manual_order";
import { errorText } from "../lib/errors";
import {
  ORDER_ACTION_LABELS,
  PRICE_TYPE_LABELS,
  buildOrderPayload,
  closeableOf,
  fmt,
  isBuyAction,
  resolveOpponentPrice,
  topOfBook,
  validateOrder,
  type OrderAction,
  type PriceType,
} from "../lib/order";

const props = withDefaults(
  defineProps<{
    contract: string;
    quote: QuoteSnapshot | null;
    /** 后端 positions（柜台快照优先，LOCAL 仅回退/诊断） */
    positions: Position[];
    /** 紧凑模式（详情页侧栏） */
    compact?: boolean;
    /** 是否已激活交易账号（W3-01：无 activeId 禁止下单） */
    accountActive?: boolean;
    /** 可平量来源（W3-04：BROKER/LOCAL 不得混淆） */
    positionSource?: "LOCAL" | "BROKER";
    brokerCheckedAt?: string | null;
    positionsLoading?: boolean;
    positionsError?: string | null;
  }>(),
  {
    compact: false,
    accountActive: true,
    positionSource: "LOCAL",
    brokerCheckedAt: null,
    positionsLoading: false,
    positionsError: null,
  },
);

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

/** 可用于平仓限制的可平量：仅柜台权威快照（BROKER 且刷新未失败）。
 *  LOCAL/接口失败时返回 null——不得用本地投影禁用或截断平仓，交后端 409 兜底（W3-05）。 */
const brokerCloseable = computed<{ long: number; short: number } | null>(() => {
  if (props.positionSource !== "BROKER" || props.positionsError) return null;
  return closeable.value;
});

/** 当前价型下按动作方向取价（平多卖出→买一，平空买入→卖一）。 */
function _orderPrice(action: OrderAction): number | null {
  switch (priceType.value) {
    case "OPPONENT":
      return resolveOpponentPrice(props.quote, isBuyAction(action));
    case "LIMIT":
      return manualPrice.value;
    case "LAST":
      return lastPrice.value;
    default:
      return null; // 市价
  }
}

/** 面板委托价展示（买多视角）。 */
const displayPrice = computed(() => _orderPrice("OPEN_LONG"));

/** 平仓方向的可平量边界；非柜台权威快照或开仓返回 null（不做前端限制）。 */
function _closeableLimit(action: OrderAction): number | null {
  if (brokerCloseable.value === null) return null;
  if (action === "CLOSE_LONG") return brokerCloseable.value.long;
  if (action === "CLOSE_SHORT") return brokerCloseable.value.short;
  return null;
}

/** 平仓数量不得超过对应方向可平量；返回是否仍可提交。
 *  开仓/非 BROKER 不限额；可平量为 0 时按钮已禁用，这里兜底防 Enter/程序化调用。 */
function _applyCloseLimit(action: OrderAction): boolean {
  const limit = _closeableLimit(action);
  if (limit === null) return true;
  if (limit <= 0) return false;
  if (quantity.value > limit) quantity.value = limit;
  return true;
}

/** 平仓按钮提示：仅 BROKER 快照展示“柜台可平”，其余交后端校验。 */
function _closeTitle(action: OrderAction): string {
  const label = ORDER_ACTION_LABELS[action];
  const direction = action === "CLOSE_LONG" ? "卖出报单 direction=SHORT" : "买入报单 direction=LONG";
  const limit = _closeableLimit(action);
  return limit === null
    ? `${label}（${direction}）；无可信柜台可平量，提交后以柜台校验为准`
    : `${label}（${direction}）；柜台可平 ${limit} 手`;
}

function _summary(action: OrderAction): string {
  const rawPrice = _orderPrice(action);
  const price =
    priceType.value === "MARKET"
      ? "市价（对手价追单）"
      : rawPrice !== null
        ? fmt(rawPrice)
        : "--";
  return `${props.contract} ${ORDER_ACTION_LABELS[action]} ${quantity.value} 手 @ ${price}（${PRICE_TYPE_LABELS[priceType.value]}）`;
}

function _submit(action: OrderAction) {
  if (!props.accountActive) {
    errorMsg.value = "未激活交易账号，无法下单；请先在交易账号页激活";
    return;
  }
  if (submitting.value) return;
  if (!_applyCloseLimit(action)) return;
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
  if (!pending.value || submitting.value) return;
  if (!props.accountActive) {
    errorMsg.value = "未激活交易账号，无法下单";
    pending.value = null;
    return;
  }
  if (!_applyCloseLimit(pending.value.action)) {
    errorMsg.value = "平仓数量超过可平量，请调整数量后重试";
    pending.value = null;
    return;
  }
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

/** 提交中禁止取消/关闭确认框，避免“请求未返回但提示已消失”。 */
function _cancelConfirm() {
  if (submitting.value) return;
  pending.value = null;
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

    <n-alert
      v-if="!accountActive"
      type="warning"
      title="未激活交易账号，无法下单"
      style="margin-bottom: 10px"
      data-testid="order-no-account"
    >
      <n-button size="tiny" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
    </n-alert>
    <n-alert
      v-else-if="positionsError"
      type="error"
      :title="`持仓数据加载失败：${errorText(positionsError)}`"
      style="margin-bottom: 10px"
      data-testid="order-positions-error"
    />
    <!-- 提交类错误：5s 自动消失；提交中禁关闭。 -->
    <ErrorNotice
      :message="errorMsg"
      :auto-dismiss-ms="5000"
      :busy="submitting"
      data-testid="order-error"
      @close="errorMsg = null"
    />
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
      <span v-if="accountActive" class="op-closeable" data-testid="order-closeable">
        <template v-if="positionsLoading">可平量加载中…</template>
        <template v-else>
          可平：多 {{ closeable.long }} / 空 {{ closeable.short }}
          <SourceBadge
            :source="positionSource"
            :checked-at="brokerCheckedAt"
            broker-label="CTP 柜台"
            local-label="本地投影"
            :failed="!!positionsError"
          />
        </template>
      </span>
    </div>
    <div class="op-qty">
      <n-button size="small" @click="_adjust(-1)" :disabled="quantity <= 1">−</n-button>
      <n-input-number v-model:value="quantity" :min="1" :max="1000" size="small" style="flex: 1" />
      <n-button size="small" @click="_adjust(1)">+</n-button>
      <n-button v-for="q in [5, 10]" :key="q" size="small" @click="quantity = q">{{ q }}</n-button>
    </div>

    <div class="op-actions">
      <button class="op-btn op-buy" :disabled="submitting || !accountActive" @click="_submit('OPEN_LONG')">买多</button>
      <button class="op-btn op-sell" :disabled="submitting || !accountActive" @click="_submit('OPEN_SHORT')">卖空</button>
      <button
        class="op-btn op-close"
        :disabled="submitting || !accountActive || (brokerCloseable !== null && brokerCloseable.long <= 0)"
        :title="_closeTitle('CLOSE_LONG')"
        data-testid="order-close-long"
        @click="_submit('CLOSE_LONG')"
      >
        平多
      </button>
      <button
        class="op-btn op-close"
        :disabled="submitting || !accountActive || (brokerCloseable !== null && brokerCloseable.short <= 0)"
        :title="_closeTitle('CLOSE_SHORT')"
        data-testid="order-close-short"
        @click="_submit('CLOSE_SHORT')"
      >
        平空
      </button>
    </div>

    <n-dialog
      v-if="pending"
      :show="!!pending"
      preset="dialog"
      :title="pending ? `${ORDER_ACTION_LABELS[pending.action]}确认` : '下单确认'"
      :content="pending.summary"
      positive-text="确认提交"
      negative-text="取消"
      :mask-closable="!submitting"
      :close-on-esc="!submitting"
      :positive-button-props="{ loading: submitting }"
      :negative-button-props="{ disabled: submitting }"
      @positive-click="_confirm"
      @negative-click="_cancelConfirm"
      @close="_cancelConfirm"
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
.op-closeable {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  flex-wrap: wrap;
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
  background: var(--bg-surface-2);
  color: var(--text-primary);
  border: 1px solid var(--border-strong);
}
</style>
