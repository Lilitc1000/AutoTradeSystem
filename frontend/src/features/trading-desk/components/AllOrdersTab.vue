<script setup lang="ts">
/** 工作台 · 委托 Tab（R-26）：全部订单历史只读分页。
 *
 *  与挂单 Tab 语义不同：这里含活动单与终态单，只提供筛选/分页/只读详情，
 *  不渲染撤单/改价按钮、不发写请求（INV-ARCH-14）。
 */
import { computed, h, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NDataTable,
  NEmpty,
  NInput,
  NPagination,
  NSelect,
  NSpin,
  NTag,
} from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import { ordersApi } from "../../../api/orders";
import type { Order } from "../../../api/types";
import { errorText } from "../../../lib/errors";
import { fmt } from "../../../lib/format";
import { orderDirectionLabel, orderOffsetLabel, orderStatusLabel } from "../../../lib/status_text";
import { brokerOrderTime, localReceiveTime } from "../../../lib/time_display";
import OrderDetailModal from "./OrderDetailModal.vue";
import { usePagedList, PAGE_SIZES } from "../../../shared/composables/usePagedList";

const props = defineProps<{
  accountId: number | null;
  ownerId: number | null;
  readOnly: boolean;
  active: boolean;
  refreshToken: number;
}>();

const list = usePagedList<Order>();
const pageSizes = [...PAGE_SIZES];
const contractFilter = ref("");
const statusFilter = ref<string | null>(null);
const directionFilter = ref<string | null>(null);
const offsetFilter = ref<string | null>(null);
const detailOpen = ref(false);
const detailOrder = ref<Order | null>(null);

const hasScope = computed(() => props.accountId !== null || props.ownerId !== null);
const scopeKey = computed(() =>
  props.ownerId !== null ? `owner:${props.ownerId}` : props.accountId !== null ? `account:${props.accountId}` : "none",
);

const statusOptions = [
  { label: "待报", value: "PENDING" },
  { label: "已报", value: "SUBMITTED" },
  { label: "部分成交", value: "PARTIAL" },
  { label: "全部成交", value: "FILLED" },
  { label: "已撤销", value: "CANCELLED" },
  { label: "已拒绝", value: "REJECTED" },
];
const directionOptions = [
  { label: "多", value: "LONG" },
  { label: "空", value: "SHORT" },
];
const offsetOptions = [
  { label: "开仓", value: "OPEN" },
  { label: "平仓", value: "CLOSE" },
];

async function loader(page: number, limit: number) {
  const resp = await ordersApi.query({
    accountId: props.ownerId !== null ? null : props.accountId,
    ownerId: props.ownerId,
    status: statusFilter.value,
    contract: contractFilter.value.trim() || null,
    direction: directionFilter.value,
    offset: offsetFilter.value,
    page,
    limit,
  });
  return { rows: resp.orders, total: resp.total ?? resp.orders.length };
}

function bind(): void {
  list.bind(loader, scopeKey.value);
}

function ensureLoaded(): void {
  if (!props.active) return;
  bind();
  if (!hasScope.value) {
    list.reset();
    return;
  }
  if (!list.loaded.value) void list.load();
}

watch(scopeKey, () => {
  // 账号/owner 切换：筛选清空、分页由 bind 回到第 1 页；同 scope 内保留页码。
  contractFilter.value = "";
  statusFilter.value = null;
  directionFilter.value = null;
  offsetFilter.value = null;
  detailOpen.value = false;
  detailOrder.value = null;
  bind();
  ensureLoaded();
}, { immediate: true });

watch(
  () => props.active,
  (active) => {
    if (active) ensureLoaded();
  },
);

watch(
  () => props.refreshToken,
  () => {
    if (!props.active || !hasScope.value || !list.loaded.value) return;
    void list.load({ silent: true });
  },
);

function applyFilter(): void {
  void list.reload();
}

function openDetail(row: Order): void {
  detailOrder.value = row;
  detailOpen.value = true;
}

function _statusType(status: string): "info" | "warning" | "success" | "error" | "default" {
  if (status === "PENDING" || status === "SUBMITTED") return "info";
  if (status === "PARTIAL") return "warning";
  if (status === "FILLED") return "success";
  if (status === "REJECTED") return "error";
  return "default";
}

const columns = computed<DataTableColumns<Order>>(() => [
  {
    title: "合约",
    key: "contract",
    render: (row) => h("span", { class: "num", "data-testid": "all-orders-contract" }, row.contract),
  },
  {
    title: "方向",
    key: "direction",
    render: (row) =>
      h(NTag, { type: row.direction === "LONG" ? "error" : "success", size: "small", bordered: false }, () =>
        orderDirectionLabel(row.direction),
      ),
  },
  { title: "开平", key: "offset", render: (row) => h("span", { class: "text-secondary" }, orderOffsetLabel(row.offset)) },
  {
    title: "价格",
    key: "price",
    render: (row) =>
      h(
        "span",
        { class: "num" },
        row.price_type === "LIMIT" ? fmt(row.limit_price) : row.price_type === "MARKET" ? "市价" : row.price_type,
      ),
  },
  { title: "数量", key: "quantity", render: (row) => h("span", { class: "num" }, fmt(row.quantity, 0)) },
  { title: "已成交", key: "filled_quantity", render: (row) => h("span", { class: "num text-secondary" }, fmt(row.filled_quantity, 0)) },
  {
    title: "状态",
    key: "status",
    render: (row) =>
      h(NTag, { type: _statusType(row.status), size: "small", bordered: false }, () => orderStatusLabel(row.status)),
  },
  { title: "柜台时间", key: "broker_insert_time", render: (row) => h("span", { class: "num text-tertiary" }, brokerOrderTime(row.broker_insert_time, row.broker_trading_day)) },
  { title: "本地接收时间", key: "created_at", render: (row) => h("span", { class: "num text-tertiary" }, localReceiveTime(row.local_received_at ?? row.created_at)) },
  {
    title: "",
    key: "detail",
    width: 64,
    align: "right",
    render: (row) =>
      h(
        NButton,
        {
          size: "tiny",
          quaternary: true,
          "data-testid": `all-orders-detail-${row.order_id}`,
          title: "订单详情",
          onClick: () => openDetail(row),
        },
        () => "详情",
      ),
  },
]);
</script>

<template>
  <div class="tab-body" data-testid="all-orders-tab">
    <div class="tab-toolbar">
      <div class="filters">
        <n-input
          v-model:value="contractFilter"
          size="small"
          clearable
          placeholder="合约"
          style="width: 160px"
          data-testid="all-orders-contract-filter"
          @keyup.enter="applyFilter"
        />
        <n-select v-model:value="statusFilter" size="small" clearable :options="statusOptions" placeholder="全部状态" style="width: 130px" data-testid="all-orders-status" />
        <n-select v-model:value="directionFilter" size="small" clearable :options="directionOptions" placeholder="方向" style="width: 100px" data-testid="all-orders-direction" />
        <n-select v-model:value="offsetFilter" size="small" clearable :options="offsetOptions" placeholder="开平" style="width: 100px" data-testid="all-orders-offset" />
        <n-button size="small" type="primary" tertiary data-testid="all-orders-apply" @click="applyFilter">查询</n-button>
      </div>
      <span class="total-hint num" data-testid="all-orders-total">共 {{ list.total.value }} 条</span>
    </div>

    <n-alert v-if="list.error.value" type="error" closable class="tab-alert" data-testid="all-orders-error">
      <div class="alert-row">
        <span>
          委托加载失败：{{ errorText(list.error.value) }}
          <template v-if="list.hasData.value">（当前展示的可能是上次成功数据）</template>
        </span>
        <n-button size="tiny" tertiary type="primary" data-testid="all-orders-retry" @click="list.load()">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-if="list.notice.value" type="warning" closable class="tab-alert" @close="list.notice.value = null">
      {{ list.notice.value }}
    </n-alert>

    <n-spin :show="list.loading.value && !list.hasData.value" class="tab-table-wrap">
      <n-empty v-if="!hasScope" description="未激活交易账号" data-testid="all-orders-empty" />
      <n-empty
        v-else-if="list.error.value && !list.hasData.value"
        description="委托数据加载失败，请重试"
        data-testid="all-orders-error-empty"
      />
      <n-empty
        v-else-if="list.loaded.value && list.total.value === 0"
        description="暂无委托"
        data-testid="all-orders-empty"
      />
      <n-data-table
        v-else
        :columns="columns"
        :data="list.rows.value"
        :bordered="false"
        size="small"
        :scroll-x="1040"
        :style="{ minHeight: '80px' }"
      />
    </n-spin>

    <div v-if="hasScope && list.total.value > 0" class="tab-pager">
      <n-pagination
        :page="list.page.value"
        :page-size="list.limit.value"
        :page-sizes="pageSizes"
        :item-count="list.total.value"
        show-size-picker
        size="small"
        data-testid="all-orders-pagination"
        @update:page="(value: number) => list.setPage(value)"
        @update:page-size="(value: number) => list.setLimit(value)"
      />
    </div>

    <OrderDetailModal v-model:show="detailOpen" :order="detailOrder" />
  </div>
</template>
