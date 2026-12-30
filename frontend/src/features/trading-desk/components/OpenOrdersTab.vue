<script setup lang="ts">
/** 工作台 · 挂单 Tab（R-26）：活动单分页 + 撤单/改价（二次确认）。
 *
 *  迁移自旧总览的当前挂单卡：活动单过滤仍由后端 `open=true` 完成；
 *  撤单/改单语义不变（202 只代表受理、超时不重发、失败保留旧值 + 中文原因）。
 *  委托 Tab 为全部订单只读，两 Tab 语义不同，允许同一订单同时出现。
 */
import { computed, h, onUnmounted, ref, watch } from "vue";
import { NAlert, NButton, NDataTable, NEmpty, NInput, NInputNumber, NModal, NPagination, NSpace, NSpin, useMessage } from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import { ordersApi, type AmendOrderIn } from "../../../api/orders";
import type { Order } from "../../../api/types";
import { amendErrorText, errorText, parseError } from "../../../lib/errors";
import { fmt, groupedInputText, parseGroupedInput } from "../../../lib/format";
import { buildAmendPayload } from "../../../lib/order";
import { orderDirectionLabel, orderOffsetLabel, orderStatusLabel } from "../../../lib/status_text";
import { PAGE_SIZE_OPTIONS } from "../../../shared/composables/usePagedList";
import OrderDetailModal from "./OrderDetailModal.vue";
import OpenOrdersBatchActions from "./OpenOrdersBatchActions.vue";
import { useOrderTabList } from "../composables/useOrderTabList";
import { buildOrderBaseColumns, buildOrderDetailColumn } from "../lib/order_table";

const props = defineProps<{
  accountId: number | null;
  ownerId: number | null;
  readOnly: boolean;
  active: boolean;
  refreshToken: number;
}>();

const message = useMessage();
const contractFilter = ref("");
/** 已按回车应用的合约筛选：批量撤单范围必须以它为准，不能把未应用的输入当成筛选。 */
const appliedContract = ref("");
/** 勾选的 order_id（当前页）；order_id 是字符串，可直接作为 Naive DataTable row-key。 */
const checkedKeys = ref<string[]>([]);
const selectedOrders = computed(() => list.rows.value.filter((row) => checkedKeys.value.includes(row.order_id)));
const selectedIds = computed(() => selectedOrders.value.map((row) => row.order_id));
const batchDisabled = computed(() => list.loading.value || !list.loaded.value || list.error.value !== null);

const { list, hasScope, scopeKey, bind, ensureLoaded } = useOrderTabList({
  accountId: () => props.accountId,
  ownerId: () => props.ownerId,
  active: () => props.active,
  filters: () => ({
    open: true,
    contract: appliedContract.value || null,
  }),
});

function applyFilter(): void {
  appliedContract.value = contractFilter.value.trim();
  void list.reload();
}

/** 批量撤单完成：成功清选择；无论成功失败都静默刷新，失败时选择按当前行收敛。 */
function onBatchDone(ok: boolean): void {
  if (ok) checkedKeys.value = [];
  void list.load({ silent: true });
}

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

// ---- 撤单 / 改价 ---------------------------------------------------------
const cancellingId = ref<string | null>(null);
const amending = ref(false);
let _pollToken = 0;

// ---- 只读详情（不受 readOnly 限制） --------------------------------------
const detailOpen = ref(false);
const detailOrder = ref<Order | null>(null);

function openDetail(order: Order): void {
  detailOrder.value = order;
  detailOpen.value = true;
}

type ConfirmState = { kind: "cancel"; order: Order } | { kind: "amend"; order: Order };
const confirmState = ref<ConfirmState | null>(null);
const confirmBusy = computed(() => cancellingId.value !== null || amending.value);

const amendOpen = ref(false);
const amendTarget = ref<Order | null>(null);
const amendPrice = ref<number | null>(null);
const amendQuantity = ref<number | null>(null);
const amendError = ref<string | null>(null);
const amendFilled = computed(() => Number(amendTarget.value?.filled_quantity ?? 0));
/** 原单剩余量（原总量 − 已成交）：用户改目标总量时可对照，避免把总量改到剩余量以下。 */
const amendRemain = computed(() => {
  const total = Number(amendTarget.value?.quantity ?? 0);
  return Math.max(0, (Number.isFinite(total) ? total : 0) - amendFilled.value);
});
const amendPayload = computed<AmendOrderIn | null>(() =>
  amendTarget.value === null ? null : buildAmendPayload(amendTarget.value, amendPrice.value, amendQuantity.value),
);
const amendValid = computed(() => {
  if (amendTarget.value === null) return false;
  const price = amendPrice.value;
  if (price === null || !Number.isFinite(price) || price <= 0) return false;
  const qty = amendQuantity.value;
  if (qty === null || !Number.isInteger(qty) || qty <= amendFilled.value) return false;
  return amendPayload.value !== null;
});

const confirmContent = computed(() => {
  const state = confirmState.value;
  if (state === null) return "";
  const order = state.order;
  if (state.kind === "cancel") {
    return `撤销 ${order.contract} ${orderDirectionLabel(order.direction)}${orderOffsetLabel(order.offset)} ${fmt(order.quantity, 0)} 手（已成交 ${fmt(order.filled_quantity, 0)}）？撤单后不可恢复。`;
  }
  return `将撤销 ${order.contract} ${orderDirectionLabel(order.direction)}${orderOffsetLabel(order.offset)} 原单，并以 ${fmt(amendPrice.value)} 的限价、总量 ${fmt(amendQuantity.value, 0)} 手重新挂出（重下量 = 总量 − 已成交）。`;
});

function _abortPending(): void {
  _pollToken += 1;
  cancellingId.value = null;
  amending.value = false;
  confirmState.value = null;
  amendOpen.value = false;
  amendTarget.value = null;
  amendError.value = null;
}

function _canAmend(order: Order): boolean {
  return order.instance_id === "manual" && (order.status === "PENDING" || order.status === "SUBMITTED") && order.price_type === "LIMIT";
}

function _statusType(status: string): "info" | "warning" | "success" | "default" {
  if (status === "PENDING" || status === "SUBMITTED") return "info";
  if (status === "PARTIAL") return "warning";
  if (status === "FILLED") return "success";
  return "default";
}

function askCancel(order: Order): void {
  if (confirmBusy.value) return;
  if (props.readOnly) {
    message.warning("正在只读查看他人账号，不能撤单");
    return;
  }
  confirmState.value = { kind: "cancel", order };
}

function openAmend(order: Order): void {
  if (confirmBusy.value) return;
  if (props.readOnly) {
    message.warning("正在只读查看他人账号，不能改单");
    return;
  }
  amendTarget.value = order;
  amendPrice.value = order.limit_price === null ? null : Number(order.limit_price);
  amendQuantity.value = Math.trunc(Number(order.quantity));
  amendError.value = null;
  amendOpen.value = true;
}

function askAmend(): void {
  const target = amendTarget.value;
  if (target === null || amending.value) return;
  if (!amendValid.value) {
    amendError.value =
      amendQuantity.value !== null && amendQuantity.value <= amendFilled.value
        ? `目标总量必须大于已成交量 ${fmt(amendFilled.value, 0)}`
        : "请修改价格或数量后再提交";
    return;
  }
  amendError.value = null;
  confirmState.value = { kind: "amend", order: target };
}

function closeAmend(): void {
  if (amending.value) return;
  amendOpen.value = false;
  amendTarget.value = null;
  amendError.value = null;
}

function onConfirmShow(value: boolean): void {
  if (!value && !confirmBusy.value) confirmState.value = null;
}

function confirmAction(): void {
  const state = confirmState.value;
  if (state === null) return;
  confirmState.value = null;
  if (state.kind === "cancel") void _submitCancel(state.order);
  else void _submitAmend(state.order);
}

async function _refreshList(silent = false): Promise<void> {
  if (silent) await list.load({ silent: true });
  else await list.load();
}

async function _submitCancel(order: Order): Promise<void> {
  if (cancellingId.value !== null) return;
  cancellingId.value = order.order_id;
  const startedScope = scopeKey.value;
  const token = ++_pollToken;
  try {
    await ordersApi.cancel(order.order_id, {
      ...(props.accountId !== null && props.ownerId === null ? { account_id: props.accountId } : {}),
      reason: "user_cancel",
    });
    message.success(`撤单已提交：${order.contract}`);
    await _refreshList(true);
    await _pollCancelled(order.order_id, startedScope, token);
  } catch (e) {
    message.error(errorText(e), { duration: 5000 });
    void _refreshList(true);
  } finally {
    if (token === _pollToken) cancellingId.value = null;
  }
}

async function _pollCancelled(orderId: string, startedScope: string, token: number): Promise<void> {
  for (let i = 0; i < 10; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    if (token !== _pollToken || scopeKey.value !== startedScope) return;
    try {
      // 撤单确认轮询：与列表上限一致取 500 条，避免订单多时目标单在 100 条外
      // 被误判为“未确认”（后端 limit 上限 500）。
      const resp = await ordersApi.query({
        accountId: props.ownerId !== null ? null : props.accountId,
        ownerId: props.ownerId,
        page: 1,
        limit: 500,
      });
      if (token !== _pollToken || scopeKey.value !== startedScope) return;
      const row = resp.orders.find((item) => item.order_id === orderId);
      if (!row) continue;
      if (row.status === "CANCELLED") {
        message.success(`已撤单：${row.contract}`);
        await _refreshList(true);
        return;
      }
      if (row.status === "FILLED" || row.status === "REJECTED") {
        message.warning(`订单已转为「${orderStatusLabel(row.status)}」，撤单未生效`, {
          duration: 5000,
        });
        await _refreshList(true);
        return;
      }
      await _refreshList(true);
    } catch {
      // 轮询失败继续下一轮；最终统一提示未确认。
    }
  }
  if (token === _pollToken) {
    message.warning("撤单状态未确认，请刷新订单列表查看", { duration: 5000 });
  }
}

async function _submitAmend(order: Order): Promise<void> {
  if (amending.value) return;
  const payload = amendPayload.value;
  if (payload === null) {
    amendError.value = "请修改价格或数量后再提交";
    return;
  }
  amending.value = true;
  amendError.value = null;
  try {
    await ordersApi.amend(order.order_id, { ...payload, reason: "user_amend" });
    message.success("改单已投递，新单尚未确认，请刷新订单列表核对");
    amendOpen.value = false;
    amendTarget.value = null;
    void _refreshList(true);
  } catch (e) {
    const info = parseError(e);
    amendError.value = amendErrorText(e);
    if (info.status === 504 || info.status === 502) void _refreshList(true);
  } finally {
    amending.value = false;
  }
}

async function refreshFromAmendError(): Promise<void> {
  await _refreshList(true);
  closeAmend();
}

watch(
  scopeKey,
  () => {
    // 账号/owner 切换：筛选清空、分页由 bind 回到第 1 页；同 scope 内保留页码。
    contractFilter.value = "";
    appliedContract.value = "";
    checkedKeys.value = [];
    detailOpen.value = false;
    detailOrder.value = null;
    _abortPending();
    bind();
    ensureLoaded();
  },
  { immediate: true },
);

// 页码/每页条数/已应用筛选变化时清空勾选；列表刷新后只保留仍存在的行。
watch([() => list.page.value, () => list.limit.value, appliedContract], () => {
  checkedKeys.value = [];
});
watch(
  () => list.rows.value,
  (rows) => {
    const ids = new Set(rows.map((row) => row.order_id));
    checkedKeys.value = checkedKeys.value.filter((id) => ids.has(id));
  },
);

onUnmounted(() => {
  _abortPending();
});

const columns = computed<DataTableColumns<Order>>(() => {
  const base = buildOrderBaseColumns({ statusType: _statusType });
  const detailColumn = buildOrderDetailColumn("order-detail-", openDetail);
  if (props.readOnly) return [...base, detailColumn];
  const selectionColumn: DataTableColumns<Order>[number] = { type: "selection", width: 40 };
  return [
    selectionColumn,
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
                  disabled: cancellingId.value !== null || amending.value,
                  "data-testid": `order-amend-${row.order_id}`,
                  onClick: () => openAmend(row),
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
              loading: cancellingId.value === row.order_id,
              disabled: cancellingId.value !== null && cancellingId.value !== row.order_id,
              "data-testid": `order-cancel-${row.order_id}`,
              onClick: () => askCancel(row),
            },
            () => "撤单",
          ),
        ]),
    },
    detailColumn,
  ];
});
</script>

<template>
  <div class="tab-body" data-testid="open-orders-tab">
    <div class="tab-toolbar">
      <div class="filters">
        <n-input
          v-model:value="contractFilter"
          size="small"
          clearable
          placeholder="按合约筛选（回车应用）"
          style="width: 200px"
          data-testid="open-orders-contract-filter"
          @keyup.enter="applyFilter"
        />
        <n-button size="small" tertiary :loading="list.loading.value" data-testid="open-orders-refresh" @click="list.load()"> 刷新挂单 </n-button>
        <OpenOrdersBatchActions
          :account-id="accountId"
          :read-only="readOnly"
          :selected-ids="selectedIds"
          :selected-orders="selectedOrders"
          :contract-filter="appliedContract"
          :total="list.total.value"
          :disabled="batchDisabled"
          @done="onBatchDone"
        />
      </div>
      <span class="total-hint num" data-testid="open-orders-total">
        <template v-if="!readOnly && selectedIds.length > 0">已选 {{ selectedIds.length }} 笔 · </template>共 {{ list.total.value }} 条
      </span>
    </div>

    <n-alert v-if="list.error.value" type="error" closable class="tab-alert" data-testid="open-orders-error">
      <div class="alert-row">
        <span>
          挂单加载失败：{{ errorText(list.error.value) }}
          <template v-if="list.hasData.value">（当前展示的可能是上次成功数据）</template>
        </span>
        <n-button size="tiny" tertiary type="primary" data-testid="open-orders-retry" @click="list.load()">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-if="list.notice.value" type="warning" closable class="tab-alert" @close="list.notice.value = null">
      {{ list.notice.value }}
    </n-alert>

    <n-spin :show="list.loading.value && !list.hasData.value" class="tab-table-wrap">
      <n-empty v-if="!hasScope" description="未激活交易账号" data-testid="open-orders-empty" />
      <n-empty v-else-if="list.error.value && !list.hasData.value" description="挂单数据加载失败，请重试" data-testid="open-orders-error-empty" />
      <n-empty v-else-if="!list.loaded.value" description="挂单加载中…" data-testid="open-orders-loading" />
      <n-empty v-else-if="list.total.value === 0" description="暂无挂单" data-testid="open-orders-empty" />
      <n-data-table
        v-else
        :columns="columns"
        :data="list.rows.value"
        :row-key="(row: Order) => row.order_id"
        v-model:checked-row-keys="checkedKeys"
        :bordered="false"
        size="small"
        :scroll-x="1080"
        :style="{ minHeight: '80px' }"
      />
    </n-spin>

    <div v-if="hasScope && list.total.value > 0" class="tab-pager">
      <n-pagination
        :page="list.page.value"
        :page-size="list.limit.value"
        :page-sizes="PAGE_SIZE_OPTIONS"
        :item-count="list.total.value"
        show-size-picker
        size="small"
        data-testid="open-orders-pagination"
        @update:page="(value: number) => list.setPage(value)"
        @update:page-size="(value: number) => list.setLimit(value)"
      />
    </div>

    <OrderDetailModal v-model:show="detailOpen" :order="detailOrder" />

    <!-- 撤单/改单二次确认：与改单弹窗同一套 z-index 管理。 -->
    <n-modal
      :show="confirmState !== null"
      preset="dialog"
      :type="confirmState?.kind === 'cancel' ? 'warning' : 'info'"
      :title="confirmState?.kind === 'cancel' ? '确认撤单' : '确认改价/改量'"
      :content="confirmContent"
      :positive-text="confirmState?.kind === 'cancel' ? '确认撤单' : '确认改单'"
      negative-text="取消"
      :mask-closable="!confirmBusy"
      :close-on-esc="!confirmBusy"
      :closable="!confirmBusy"
      :positive-button-props="{
        loading: confirmBusy,
        type: confirmState?.kind === 'cancel' ? 'error' : 'primary',
      }"
      :negative-button-props="{ disabled: confirmBusy }"
      @update:show="onConfirmShow"
      @positive-click="confirmAction"
      @negative-click="confirmState = null"
      @close="confirmState = null"
    />

    <n-modal
      v-model:show="amendOpen"
      preset="card"
      title="改价/改量"
      :style="{ width: 'var(--modal-w-sm)', maxWidth: 'var(--modal-viewport-cap)' }"
      :mask-closable="!amending"
      :close-on-esc="!amending"
      :closable="!amending"
    >
      <n-space v-if="amendTarget" vertical :size="12">
        <div class="amend-summary">
          <span class="num">{{ amendTarget.contract }}</span>
          <span class="text-secondary">{{ orderDirectionLabel(amendTarget.direction) }}{{ orderOffsetLabel(amendTarget.offset) }}</span>
          <span class="num text-tertiary">
            原价 {{ fmt(amendTarget.limit_price) }} · 原量 {{ fmt(amendTarget.quantity, 0) }} 手 · 已成交
            {{ fmt(amendTarget.filled_quantity, 0) }}
          </span>
        </div>
        <div class="amend-field">
          <span class="amend-label">限价</span>
          <n-input-number
            v-model:value="amendPrice"
            :min="0"
            :step="1"
            :show-button="false"
            :disabled="amending"
            :format="(value: number | null) => groupedInputText(value)"
            :parse="parseGroupedInput"
            data-testid="amend-price"
          />
          <div class="amend-hint text-tertiary">价格按合约最小变动价位（tick）对齐，未对齐会被柜台拒绝。</div>
        </div>
        <div class="amend-field">
          <span class="amend-label">目标总数量</span>
          <n-input-number
            v-model:value="amendQuantity"
            :min="amendFilled + 1"
            :precision="0"
            :step="1"
            :show-button="false"
            :disabled="amending"
            data-testid="amend-quantity"
          />
        </div>
        <div class="amend-hint text-tertiary">
          目标总数量须大于已成交 {{ amendFilled }} 手（原单剩余 {{ amendRemain }} 手）；改单 = 撤销原单 + 按新价格、新总量重下剩余量。
        </div>
        <div class="amend-hint text-tertiary">仅支持未成交的手工限价单，部分成交请先撤单。</div>
        <n-alert v-if="amendError" type="error" :bordered="false" data-testid="amend-error">
          <div class="alert-row">
            <span>{{ amendError }}</span>
            <n-button size="tiny" tertiary type="primary" :disabled="amending" data-testid="amend-refresh" @click="refreshFromAmendError">刷新订单</n-button>
          </div>
        </n-alert>
        <div class="modal-actions">
          <n-button :disabled="amending" @click="closeAmend">取消</n-button>
          <n-button type="primary" :loading="amending" :disabled="!amendValid" data-testid="amend-submit" @click="askAmend"> 提交改单 </n-button>
        </div>
      </n-space>
    </n-modal>
  </div>
</template>
