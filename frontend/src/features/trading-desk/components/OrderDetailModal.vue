<script setup lang="ts">
/** 订单只读详情（R-26）：挂单/委托 Tab 共用；不发起写请求。
 *
 *  数据直接取列表行（订单列表已含全部展示字段），避免再引入第二套订单详情 API。
 */
import { NModal, NTag } from "naive-ui";
import type { Order } from "../../../api/types";
import { fmt } from "../../../lib/format";
import { orderDirectionLabel, orderOffsetLabel, orderStatusLabel } from "../../../lib/status_text";
import { brokerOrderTime, localReceiveTime } from "../../../lib/time_display";

defineProps<{
  show: boolean;
  order: Order | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
}>();

function _price(order: Order): string {
  if (order.price_type === "LIMIT") return fmt(order.limit_price);
  return order.price_type === "MARKET" ? "市价" : order.price_type;
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="订单详情"
    :style="{ width: 'var(--modal-w-md)', maxWidth: 'var(--modal-viewport-cap)' }"
    data-testid="order-detail-modal"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <template v-if="order">
      <div class="detail-grid" data-testid="order-detail-body">
        <div class="detail-item">
          <span class="detail-label">合约</span>
          <span class="detail-value num" data-testid="order-detail-contract">{{ order.contract }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">品种</span>
          <span class="detail-value num">{{ order.symbol }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">方向</span>
          <span class="detail-value">{{ orderDirectionLabel(order.direction) }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">开平</span>
          <span class="detail-value">{{ orderOffsetLabel(order.offset) }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">价格类型</span>
          <span class="detail-value">{{ order.price_type === "LIMIT" ? "限价" : order.price_type === "MARKET" ? "市价" : order.price_type }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">价格</span>
          <span class="detail-value num" data-testid="order-detail-price">{{ _price(order) }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">数量</span>
          <span class="detail-value num">{{ fmt(order.quantity, 0) }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">已成交</span>
          <span class="detail-value num">{{ fmt(order.filled_quantity, 0) }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">成交均价</span>
          <span class="detail-value num">{{ fmt(order.avg_fill_price) }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">状态</span>
          <span class="detail-value">
            <n-tag size="small" :bordered="false">{{ orderStatusLabel(order.status) }}</n-tag>
          </span>
        </div>
        <div class="detail-item">
          <span class="detail-label">订单号</span>
          <span class="detail-value num">{{ order.order_id }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">来源</span>
          <span class="detail-value">{{ order.instance_id === "manual" ? "手动" : `策略 ${order.instance_id}` }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">柜台时间</span>
          <span class="detail-value num">{{ brokerOrderTime(order.broker_insert_time, order.broker_trading_day) }}</span>
        </div>
        <div class="detail-item">
          <span class="detail-label">本地接收时间</span>
          <span class="detail-value num">{{ localReceiveTime(order.local_received_at ?? order.created_at, { seconds: true }) }}</span>
        </div>
        <div v-if="order.reject_reason" class="detail-item detail-item-wide">
          <span class="detail-label">拒单原因</span>
          <span class="detail-value text-down">{{ order.reject_reason }}</span>
        </div>
      </div>
    </template>
    <p v-else class="text-tertiary">未选择订单</p>
  </n-modal>
</template>

<style scoped>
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
.detail-item-wide {
  grid-column: 1 / -1;
}
.detail-label {
  flex: 0 0 84px;
  font-size: 12px;
  color: var(--text-secondary);
}
.detail-value {
  font-size: 13px;
  color: var(--text-primary);
  word-break: break-all;
}
@media (max-width: 760px) {
  .detail-grid {
    grid-template-columns: 1fr;
  }
}
</style>
