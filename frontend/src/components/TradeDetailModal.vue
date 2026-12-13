/** 成交详情（S-07 / W12-B1-C06b）：总览“成交动态”与 K 线买卖点共用的唯一详情。
 *
 *  约束：
 *  - 用列表项 `id`（DB 主键）调用 `/api/trading/trades/{id}`，不用柜台 TradeID；
 *  - 字段齐全：品种/方向/开平/时间/价/手数/订单号/手续费/盈亏（另含成交编号/日期）；
 *    缺失一律显示“未知”，不得用 0 或 `--` 冒充；
 *  - 不展示 account_id（V18：界面禁止出现资金账号）；
 *  - 组件内自取数（详情弹窗独立），loading/error/empty 三态；错误在弹窗内，
 *    文案走 lib/errors，不展示 API 原文。
 */
<script setup lang="ts">
import { ref, watch } from "vue";
import { NAlert, NButton, NModal } from "naive-ui";
import { tradesApi, type TradeDetail } from "../api/trades";
import { errorText } from "../lib/errors";
import { changeClass, fmt } from "../lib/format";
import { orderDirectionLabel, orderOffsetLabel } from "../lib/status_text";
import { brokerOrderTime, brokerTradeTime, localReceiveTime } from "../lib/time_display";

const props = defineProps<{
  show: boolean;
  /** 成交列表项 `id`（DB 主键）；null = 无选择。 */
  tradeId: number | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
}>();

const detail = ref<TradeDetail | null>(null);
const loading = ref(false);
const error = ref<string | null>(null);
let _seq = 0;

function _close() {
  emit("update:show", false);
}

/** 字段缺失/后端列入 unknown_fields → “未知”（0 也可能是缺失，后端已转 null）。 */
function _text(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "未知";
  return value;
}

function _num(value: string | null | undefined, digits = 2): string {
  if (value === null || value === undefined || value === "") return "未知";
  return fmt(value, digits);
}

function _direction(): string {
  return detail.value?.direction ? orderDirectionLabel(detail.value.direction) : "未知";
}

function _offset(): string {
  return detail.value?.offset ? orderOffsetLabel(detail.value.offset) : "未知";
}

/** 盈亏附注：开仓不适用 / 无法可靠配对（契约 pnl_source）。 */
function _pnlHint(): string | null {
  if (!detail.value || detail.value.pnl !== null) return null;
  if (detail.value.pnl_source === "not_applicable") return "开仓不计算盈亏";
  if (detail.value.pnl_source === "unknown") return "无法可靠配对，暂不计算";
  return null;
}

async function _load() {
  const id = props.tradeId;
  if (id === null) {
    detail.value = null;
    loading.value = false;
    error.value = null;
    return;
  }
  const seq = ++_seq;
  loading.value = true;
  error.value = null;
  detail.value = null;
  try {
    const resp = await tradesApi.detail(id);
    if (seq !== _seq) return;
    detail.value = resp;
  } catch (e) {
    if (seq !== _seq) return;
    error.value = errorText(e);
  } finally {
    if (seq === _seq) loading.value = false;
  }
}

watch(
  () => [props.show, props.tradeId] as const,
  ([show]) => {
    if (show) void _load();
    else {
      _seq += 1;
      detail.value = null;
      error.value = null;
      loading.value = false;
    }
  },
  // 组件可能在 show/tradeId 已经为真之后才挂载（如位于懒挂载的抽屉内容里）；
  // 只靠变化监听会停在空态，必须在初次挂载时也补一次加载。
  { immediate: true },
);
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="成交详情"
    :style="{ width: '720px', maxWidth: '94vw' }"
    data-testid="trade-detail-modal"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <div v-if="loading" class="detail-loading" data-testid="trade-detail-loading" aria-busy="true">
      <span class="detail-spinner" aria-hidden="true" />
      <span class="text-tertiary">成交详情加载中…</span>
    </div>
    <n-alert v-else-if="error" type="error" data-testid="trade-detail-error">
      <div class="detail-error-row">
        <span>{{ error }}</span>
        <n-button size="tiny" tertiary type="primary" data-testid="trade-detail-retry" @click="_load">
          重试
        </n-button>
      </div>
    </n-alert>
    <div v-else-if="detail" class="detail-grid" data-testid="trade-detail-body">
      <div class="detail-item">
        <span class="detail-label">品种</span>
        <span class="detail-value num" data-testid="trade-detail-symbol">{{ _text(detail.symbol) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">合约</span>
        <span class="detail-value num" data-testid="trade-detail-contract">{{ _text(detail.contract) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">方向</span>
        <span class="detail-value" data-testid="trade-detail-direction">{{ _direction() }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">开平</span>
        <span class="detail-value" data-testid="trade-detail-offset">{{ _offset() }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">成交时间</span>
        <span class="detail-value num" data-testid="trade-detail-time">{{ brokerTradeTime(detail.ts) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">柜台时间</span>
        <span class="detail-value num" data-testid="trade-detail-broker-time">{{ brokerOrderTime(detail.broker_insert_time, detail.broker_trading_day) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">本地接收时间</span>
        <span class="detail-value num" data-testid="trade-detail-local-time">{{ localReceiveTime(detail.local_received_at ?? detail.created_at, { seconds: true }) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">成交价</span>
        <span class="detail-value num" data-testid="trade-detail-price">{{ _num(detail.price) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">手数</span>
        <span class="detail-value num" data-testid="trade-detail-quantity">{{ _num(detail.quantity, 0) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">订单号</span>
        <span class="detail-value num" data-testid="trade-detail-order-id">{{ _text(detail.order_id) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">手续费</span>
        <span class="detail-value num" data-testid="trade-detail-commission">{{ _num(detail.commission) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">盈亏</span>
        <span
          class="detail-value num"
          :class="detail.pnl !== null ? changeClass(Number(detail.pnl)) : ''"
          data-testid="trade-detail-pnl"
        >
          {{ _num(detail.pnl) }}
          <span v-if="_pnlHint()" class="detail-hint">{{ _pnlHint() }}</span>
        </span>
      </div>
      <div class="detail-item">
        <span class="detail-label">成交编号</span>
        <span class="detail-value num" data-testid="trade-detail-trade-id">{{ _text(detail.trade_id) }}</span>
      </div>
      <div class="detail-item">
        <span class="detail-label">成交日期</span>
        <span class="detail-value num" data-testid="trade-detail-trade-date">{{ _text(detail.trade_date) }}</span>
      </div>
    </div>

    <template #footer>
      <div class="detail-footer">
        <n-button size="small" @click="_close">关闭</n-button>
      </div>
    </template>
  </n-modal>
</template>

<style scoped>
.detail-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 120px;
  font-size: 13px;
}
/* 不用 NSpin 的 SVG SMIL：在部分 Chrome/GPU/弹窗焦点状态下会看起来停住。
   普通 CSS transform 动画由合成器驱动，且不依赖抽屉/Modal 的焦点陷阱。 */
.detail-spinner {
  width: 28px;
  height: 28px;
  border: 3px solid var(--border);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: detail-spin 2s linear infinite;
}
@keyframes detail-spin {
  to { transform: rotate(360deg); }
}
.detail-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.detail-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px 24px;
}
.detail-item {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}
.detail-label {
  flex: 0 0 72px;
  font-size: 12px;
  color: var(--text-secondary);
}
.detail-value {
  font-size: 13px;
  color: var(--text-primary);
  word-break: break-all;
}
.detail-hint {
  margin-left: 6px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.detail-footer {
  display: flex;
  justify-content: flex-end;
}
@media (max-width: 760px) {
  .detail-grid {
    grid-template-columns: 1fr;
  }
}
</style>
