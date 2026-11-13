<script setup lang="ts">
/** 当前挂单卡（W12-A / S-01）：只展示后端 `orders?open=true` 的活动单。
 *
 *  纯展示 + 操作入口（props/emits）：数据与撤单/改单请求由页面（HomeView）编排，
 *  避免组件内部拉取账号态。
 *
 *  入口规则（W12-B1-C05）：改价/改量仅 manual + PENDING/SUBMITTED + LIMIT；
 *  PARTIAL/策略单不提供入口（只能撤单）。撤单对全部活动单开放（含 PARTIAL）。
 */
import { computed, h } from "vue";
import { NButton, NCard, NDataTable, NEmpty, NSpin, NTag } from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import type { Order } from "../api/types";
import { errorText } from "../lib/errors";
import { fmt } from "../lib/order";
import {
  orderDirectionLabel,
  orderOffsetLabel,
  orderStatusLabel,
} from "../lib/status_text";
import { brokerOrderTime, localReceiveTime } from "../lib/time_display";

const props = defineProps<{
  orders: Order[];
  /** 无激活账号：展示空态，不发请求由页面保证。 */
  noAccount: boolean;
  /** 挂单请求错误（独立于资金/持仓）。 */
  error: string | null;
  /** 正在撤单的订单号（按钮 loading + 防重复提交）。 */
  cancellingId: string | null;
  /** 手动刷新按钮 loading。 */
  loading: boolean;
  /** P2-01：只读查看他人 owner 时隐藏撤单/改单入口。 */
  readOnly?: boolean;
}>();

const emit = defineEmits<{
  cancel: [order: Order];
  amend: [order: Order];
  refresh: [];
}>();

/** 改单入口条件与 lib/order.canAmendOrder 同源；此处只做渲染判断。 */
function _canAmend(order: Order): boolean {
  return (
    order.instance_id === "manual" &&
    (order.status === "PENDING" || order.status === "SUBMITTED") &&
    order.price_type === "LIMIT"
  );
}

function _priceText(row: Order): string {
  if (row.price_type === "LIMIT") return fmt(row.limit_price);
  return row.price_type === "MARKET" ? "市价" : row.price_type;
}

function _statusType(status: string): "info" | "warning" | "success" | "default" {
  if (status === "PENDING" || status === "SUBMITTED") return "info";
  if (status === "PARTIAL") return "warning";
  if (status === "FILLED") return "success";
  return "default";
}

/** P2-05：柜台时间原样展示（TradingDay + InsertTime，不换算）；本地接收时间按本地时区。 */
function _brokerTime(row: Order): string {
  return brokerOrderTime(row.broker_insert_time, row.broker_trading_day);
}

function _localTime(row: Order): string {
  return localReceiveTime(row.local_received_at ?? row.created_at);
}

const columns = computed<DataTableColumns<Order>>(() => {
  const base: DataTableColumns<Order> = [
  {
    title: "合约",
    key: "contract",
    render: (row) => h("span", { class: "num" }, row.contract),
  },
  {
    title: "方向",
    key: "direction",
    render: (row) =>
      h(
        NTag,
        { type: row.direction === "LONG" ? "error" : "success", size: "small", bordered: false },
        () => orderDirectionLabel(row.direction),
      ),
  },
  {
    title: "开平",
    key: "offset",
    render: (row) => h("span", { class: "text-secondary" }, orderOffsetLabel(row.offset)),
  },
  {
    title: "价格",
    key: "price",
    render: (row) => h("span", { class: "num" }, _priceText(row)),
  },
  {
    title: "数量",
    key: "quantity",
    render: (row) => h("span", { class: "num" }, fmt(row.quantity, 0)),
  },
  {
    title: "已成交",
    key: "filled_quantity",
    render: (row) => h("span", { class: "num text-secondary" }, fmt(row.filled_quantity, 0)),
  },
  {
    title: "状态",
    key: "status",
    render: (row) =>
      h(NTag, { type: _statusType(row.status), size: "small", bordered: false }, () =>
        orderStatusLabel(row.status),
      ),
  },
  {
    title: "柜台时间",
    key: "broker_insert_time",
    render: (row) => h("span", { class: "num text-tertiary" }, _brokerTime(row)),
  },
  {
    title: "本地接收时间",
    key: "created_at",
    render: (row) => h("span", { class: "num text-tertiary" }, _localTime(row)),
  },
  ];
  if (props.readOnly) return base;
  return [
    ...base,
  {
    title: "操作",
    key: "actions",
    width: 150,
    render: (row) =>
      h("div", { class: "order-actions" }, [
        _canAmend(row)
          ? h(
              NButton,
              {
                size: "tiny",
                tertiary: true,
                disabled: props.cancellingId !== null,
                "data-testid": `order-amend-${row.order_id}`,
                onClick: () => emit("amend", row),
              },
              () => "改价/改量",
            )
          : null,
        h(
          NButton,
          {
            size: "tiny",
            tertiary: true,
            type: "error",
            loading: props.cancellingId === row.order_id,
            disabled: props.cancellingId !== null && props.cancellingId !== row.order_id,
            "data-testid": `order-cancel-${row.order_id}`,
            onClick: () => emit("cancel", row),
          },
          () => "撤单",
        ),
      ]),
  },
  ];
});
</script>

<template>
  <n-card
    class="open-orders-card"
    size="small"
    data-testid="open-orders-card"
    :title="`当前挂单（${orders.length}）`"
  >
    <template #header-extra>
      <n-button
        size="tiny"
        tertiary
        :loading="loading"
        data-testid="open-orders-refresh"
        @click="emit('refresh')"
      >
        刷新挂单
      </n-button>
    </template>
    <div v-if="error" class="open-orders-error" data-testid="open-orders-error">
      挂单数据加载失败：{{ errorText(error) }}
    </div>
    <n-empty
      v-if="noAccount"
      description="未激活交易账号"
      data-testid="open-orders-empty"
    />
    <n-empty
      v-else-if="error && orders.length === 0"
      description="挂单数据加载失败，请重试"
      data-testid="open-orders-error-empty"
    />
    <!-- 首次加载：orders 尚未返回时不能先闪“暂无挂单”（空态 ≠ 加载中）。 -->
    <div v-else-if="loading && orders.length === 0" class="open-orders-loading" data-testid="open-orders-loading">
      <n-spin size="small" />
      <span class="text-tertiary">挂单加载中…</span>
    </div>
    <n-empty
      v-else-if="orders.length === 0"
      description="暂无挂单"
      data-testid="open-orders-empty"
    />
    <n-data-table
      v-else
      :columns="columns"
      :data="orders"
      :bordered="false"
      size="small"
      :scroll-x="920"
      :style="{ minHeight: '80px' }"
    />
  </n-card>
</template>

<style scoped>
.open-orders-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.open-orders-error {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--text-down);
}
.open-orders-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 80px;
  font-size: 13px;
}
.order-actions {
  display: flex;
  gap: 6px;
  flex-wrap: nowrap;
}
</style>
