<script setup lang="ts">
/** 挂单 Tab 批量撤单操作区（撤所选 / 撤全部）。
 *
 *  约束：
 *  - 二次确认必须显示实际数量与范围；已应用合约筛选时，“撤全部”只撤该合约（传 contract），
 *    不会默默撤掉筛选外订单；未筛选时才撤全部合约（不传 order_ids/contract）；
 *  - 显式 order_ids 只来自当前页勾选订单，绝不发送空数组（后端对 [] 返回 422）；
 *  - 202 仅代表撤单已提交（等待柜台确认），不是“已撤销”；错误留在弹窗内可读显示；
 *  - 成功后清选择并刷新列表；失败也刷新以对齐真实状态，但保留有效选择；
 *  - readOnly / 无账号 / 列表未就绪时禁用按钮；提交中禁止关闭/重复提交。
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { NAlert, NButton, NModal, useMessage } from "naive-ui";
import { tradeGuardApi } from "../../../api/trade_guard";
import type { Order } from "../../../api/types";
import { batchCancelNotice, batchConfirmTitle, batchOrderLine, type BatchCancelKind } from "../lib/batch_cancel";
import { tradeGuardErrorText } from "../../../components/tradeGuard/view";

interface BatchConfirm {
  kind: BatchCancelKind;
  /** 显式 order_ids；null = 不传（撤全部 / 合约筛选范围内全部）。 */
  orderIds: string[] | null;
  /** 不传 order_ids 时的合约筛选范围；null = 全部合约。 */
  contract: string | null;
  count: number;
  orders: Order[];
}

const props = defineProps<{
  accountId: number | null;
  readOnly: boolean;
  /** 当前页勾选的 order_id（与 selectedOrders 对应）。 */
  selectedIds: string[];
  selectedOrders: Order[];
  /** 已应用的合约筛选（空 = 全部合约）；决定“撤全部”的实际范围。 */
  contractFilter: string;
  /** 当前筛选下服务端活动单总数（确认弹窗展示的实际数量）。 */
  total: number;
  /** 列表加载中/失败/未就绪时禁用批量入口，避免用旧数量确认。 */
  disabled: boolean;
}>();

const emit = defineEmits<{ done: [ok: boolean] }>();
const message = useMessage();

const confirm = ref<BatchConfirm | null>(null);
const confirmError = ref<string | null>(null);
const submitting = ref(false);
let _disposed = false;

const filterText = computed(() => props.contractFilter.trim());
const baseDisabled = computed(() => props.disabled || props.readOnly || props.accountId === null);
const selectedDisabled = computed(() => baseDisabled.value || submitting.value || props.selectedIds.length === 0);
const allDisabled = computed(() => baseDisabled.value || submitting.value || props.total <= 0);
const confirmTitle = computed(() => (confirm.value ? batchConfirmTitle(confirm.value.kind) : "确认批量撤单"));
const confirmOrders = computed(() => (confirm.value?.orders ?? []).slice(0, 5));
const confirmOrderTotal = computed(() => confirm.value?.orders.length ?? 0);
const confirmSummary = computed(() => {
  const current = confirm.value;
  if (current === null) return "";
  if (current.kind === "selected") {
    return `将撤销所选 ${current.count} 笔挂单（仅所选订单，未选中的挂单不受影响）：`;
  }
  if (current.kind === "all-filtered") {
    return `将撤销合约「${current.contract ?? ""}」当前筛选范围内的全部活动挂单，共 ${current.count} 笔（仅当前合约筛选命中的挂单，其他合约不受影响）。`;
  }
  return `将撤销当前账号全部活动挂单，共 ${current.count} 笔（全部合约，不受当前分页限制）。`;
});

function openSelected(): void {
  if (selectedDisabled.value) return;
  const orders = [...props.selectedOrders];
  const ids = orders.map((order) => order.order_id);
  if (ids.length === 0) {
    message.warning("请先勾选要撤销的挂单");
    return;
  }
  confirmError.value = null;
  confirm.value = { kind: "selected", orderIds: ids, contract: null, count: ids.length, orders };
}

function openAll(): void {
  if (allDisabled.value) return;
  const count = props.total;
  if (count <= 0) {
    message.info("当前没有可撤销的挂单");
    return;
  }
  const filter = filterText.value;
  confirmError.value = null;
  confirm.value = {
    kind: filter === "" ? "all" : "all-filtered",
    orderIds: null,
    contract: filter === "" ? null : filter,
    count,
    orders: [],
  };
}

function closeConfirm(): void {
  if (submitting.value) return;
  confirm.value = null;
  confirmError.value = null;
}

function onConfirmShow(value: boolean): void {
  if (value) return;
  closeConfirm();
}

/**
 * 提交批量撤单。返回 false 是给 NModal 的信号：阻止 positive-click 自动关闭，
 * 由本组件根据结果决定关闭（成功）或保留弹窗（失败，错误显示在弹窗内）。
 */
async function submitBatch(): Promise<false> {
  const current = confirm.value;
  const accountId = props.accountId;
  if (current === null || submitting.value || accountId === null) return false;
  submitting.value = true;
  confirmError.value = null;
  try {
    const payload: { account_id: number; order_ids?: string[]; contract?: string; reason: string } = {
      account_id: accountId,
      reason: current.kind === "selected" ? "user_batch_cancel_selected" : "user_batch_cancel_all",
    };
    if (current.orderIds !== null) payload.order_ids = current.orderIds;
    else if (current.contract !== null) payload.contract = current.contract;
    const result = await tradeGuardApi.batchCancel(payload);
    if (_disposed || props.accountId !== accountId) return false;
    const notice = batchCancelNotice(result);
    if (notice.type === "success") message.success(notice.text, { duration: 5000 });
    else message.warning(notice.text, { duration: 5000 });
    // 批量撤单在账号处于正常模式时会自动切到暂停新开仓；通知顶栏立即刷新。
    window.dispatchEvent(new Event("trade-guard-changed"));
    confirm.value = null;
    confirmError.value = null;
    emit("done", true);
  } catch (e) {
    if (_disposed || props.accountId !== accountId) return false;
    confirmError.value = tradeGuardErrorText(e);
    // 失败也刷新列表：已终态/在途订单可能已变化；保留选择供重试或调整。
    emit("done", false);
  } finally {
    submitting.value = false;
  }
  return false;
}

watch([() => props.accountId, () => props.contractFilter], () => {
  if (!submitting.value) {
    confirm.value = null;
    confirmError.value = null;
  }
});

onBeforeUnmount(() => {
  _disposed = true;
});
</script>

<template>
  <span class="batch-actions">
    <n-button size="small" secondary type="error" :disabled="selectedDisabled" data-testid="open-orders-cancel-selected" @click="openSelected">
      撤所选
    </n-button>
    <n-button size="small" secondary type="error" :disabled="allDisabled" data-testid="open-orders-cancel-all" @click="openAll"> 撤全部 </n-button>

    <n-modal
      :show="confirm !== null"
      preset="dialog"
      type="warning"
      :title="confirmTitle"
      positive-text="确认撤单"
      negative-text="取消"
      :mask-closable="!submitting"
      :close-on-esc="!submitting"
      :closable="!submitting"
      :positive-button-props="{ loading: submitting, type: 'error' }"
      :negative-button-props="{ disabled: submitting }"
      :style="{ width: 'var(--modal-w-sm)', maxWidth: 'var(--modal-viewport-cap)' }"
      data-testid="batch-cancel-modal"
      @update:show="onConfirmShow"
      @positive-click="submitBatch"
      @negative-click="closeConfirm"
    >
      <div class="batch-confirm">
        <div class="batch-confirm-summary" data-testid="batch-cancel-summary">{{ confirmSummary }}</div>
        <div v-if="confirmOrders.length > 0" class="batch-confirm-list" data-testid="batch-cancel-orders">
          <div v-for="order in confirmOrders" :key="order.order_id" class="batch-confirm-item num">{{ batchOrderLine(order) }}</div>
          <div v-if="confirmOrderTotal > confirmOrders.length" class="text-tertiary">等共 {{ confirmOrderTotal }} 笔</div>
        </div>
        <div v-if="confirm?.kind !== 'selected'" class="batch-confirm-note">
          如需只撤销部分合约，请先按合约筛选后再点「撤全部」，或勾选具体挂单后点「撤所选」。
        </div>
        <div class="batch-confirm-note">提交后若账号当前为「正常」模式，将自动切换为「暂停新开仓」；恢复请到顶栏「交易保护」操作。</div>
        <div class="batch-confirm-note">撤单请求提交后不可恢复；实际结果以柜台回报为准，已成交、已撤销或已有在途撤单的挂单会被跳过。</div>
        <n-alert v-if="confirmError" type="error" :bordered="false" class="batch-confirm-error" data-testid="batch-cancel-error">
          {{ confirmError }}
        </n-alert>
      </div>
    </n-modal>
  </span>
</template>

<style scoped>
.batch-actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.batch-confirm {
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 13px;
  line-height: 1.6;
}
.batch-confirm-summary {
  color: var(--text-primary);
}
.batch-confirm-list {
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface-2);
  font-size: 12px;
  line-height: 1.8;
  max-height: 140px;
  overflow-y: auto;
}
.batch-confirm-item {
  word-break: break-all;
}
.batch-confirm-note {
  font-size: 12px;
  color: var(--text-secondary);
}
.batch-confirm-error {
  margin: 0;
}
</style>
