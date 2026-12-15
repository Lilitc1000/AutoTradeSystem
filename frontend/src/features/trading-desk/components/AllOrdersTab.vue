<script setup lang="ts">
/** 工作台 · 委托 Tab（R-26）：全部订单历史只读分页。
 *
 *  与挂单 Tab 语义不同：这里含活动单与终态单，只提供筛选/分页/只读详情，
 *  不渲染撤单/改价按钮、不发写请求（INV-ARCH-14）。
 */
import { computed, ref, watch } from "vue";
import { NAlert, NButton, NDataTable, NEmpty, NInput, NPagination, NSelect, NSpin } from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import type { Order } from "../../../api/types";
import { errorText } from "../../../lib/errors";
import { PAGE_SIZE_OPTIONS } from "../../../shared/composables/usePagedList";
import OrderDetailModal from "./OrderDetailModal.vue";
import { useOrderTabList } from "../composables/useOrderTabList";
import { buildOrderBaseColumns, buildOrderDetailColumn } from "../lib/order_table";

const props = defineProps<{
  accountId: number | null;
  ownerId: number | null;
  readOnly: boolean;
  active: boolean;
  refreshToken: number;
}>();

const contractFilter = ref("");
const statusFilter = ref<string | null>(null);
const directionFilter = ref<string | null>(null);
const offsetFilter = ref<string | null>(null);
const detailOpen = ref(false);
const detailOrder = ref<Order | null>(null);

const { list, hasScope, scopeKey, bind, ensureLoaded, applyFilter } = useOrderTabList({
  accountId: () => props.accountId,
  ownerId: () => props.ownerId,
  active: () => props.active,
  filters: () => ({
    status: statusFilter.value,
    contract: contractFilter.value.trim() || null,
    direction: directionFilter.value,
    offset: offsetFilter.value,
  }),
});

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

watch(
  scopeKey,
  () => {
    // 账号/owner 切换：筛选清空、分页由 bind 回到第 1 页；同 scope 内保留页码。
    contractFilter.value = "";
    statusFilter.value = null;
    directionFilter.value = null;
    offsetFilter.value = null;
    detailOpen.value = false;
    detailOrder.value = null;
    bind();
    ensureLoaded();
  },
  { immediate: true },
);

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
  ...buildOrderBaseColumns({
    statusType: _statusType,
    contractTestId: "all-orders-contract",
  }),
  buildOrderDetailColumn("all-orders-detail-", openDetail),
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
        <n-select
          v-model:value="statusFilter"
          size="small"
          clearable
          :options="statusOptions"
          placeholder="全部状态"
          style="width: 130px"
          data-testid="all-orders-status"
        />
        <n-select
          v-model:value="directionFilter"
          size="small"
          clearable
          :options="directionOptions"
          placeholder="方向"
          style="width: 100px"
          data-testid="all-orders-direction"
        />
        <n-select
          v-model:value="offsetFilter"
          size="small"
          clearable
          :options="offsetOptions"
          placeholder="开平"
          style="width: 100px"
          data-testid="all-orders-offset"
        />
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
      <n-empty v-else-if="list.error.value && !list.hasData.value" description="委托数据加载失败，请重试" data-testid="all-orders-error-empty" />
      <n-empty v-else-if="list.loaded.value && list.total.value === 0" description="暂无委托" data-testid="all-orders-empty" />
      <n-data-table v-else :columns="columns" :data="list.rows.value" :bordered="false" size="small" :scroll-x="1040" :style="{ minHeight: '80px' }" />
    </n-spin>

    <div v-if="hasScope && list.total.value > 0" class="tab-pager">
      <n-pagination
        :page="list.page.value"
        :page-size="list.limit.value"
        :page-sizes="PAGE_SIZE_OPTIONS"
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
