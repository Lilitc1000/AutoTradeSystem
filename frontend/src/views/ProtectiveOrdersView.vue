<script setup lang="ts">
/** 保护单管理（M4-G）：止损/止盈/移动止损的统一视图。 */
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import {
  protectiveOrdersApi,
  type ProtectiveCreatePayload,
  type ProtectiveKind,
  type ProtectiveOrderView,
  type ProtectiveStatus,
  type TrailingMode,
} from "../api/protective_orders";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { errorText } from "../lib/errors";

const message = useMessage();
const accounts = useTradeAccountsStore();
const rows = ref<ProtectiveOrderView[]>([]);
const loading = ref(false);
const saving = ref(false);
const error = ref<string | null>(null);
const filterStatus = ref<ProtectiveStatus | null>(null);
const filterKind = ref<ProtectiveKind | null>(null);
const showCreate = ref(false);
const showEdit = ref(false);
const editing = ref<ProtectiveOrderView | null>(null);

const activeId = computed(() => accounts.activeId);
const activeAccount = computed(() => accounts.active);
const noActiveAccount = computed(() => accounts.loaded && accounts.activeId === null);

const statusOptions = [
  { label: "保护中", value: "ARMED" },
  { label: "已触发", value: "TRIGGERED" },
  { label: "执行中", value: "EXECUTING" },
  { label: "已平仓", value: "FILLED" },
  { label: "已撤销", value: "CANCELLED" },
  { label: "失败", value: "REJECTED" },
];
const kindOptions = [
  { label: "止损", value: "STOP_LOSS" },
  { label: "止盈", value: "TAKE_PROFIT" },
];
const directionOptions = [
  { label: "多头持仓", value: "LONG" },
  { label: "空头持仓", value: "SHORT" },
];
const trailingOptions: { label: string; value: TrailingMode }[] = [
  { label: "不移动", value: "NONE" },
  { label: "按 tick", value: "TICKS" },
  { label: "按百分比", value: "PERCENT" },
];

const filtered = computed(() =>
  rows.value.filter((row) => {
    if (filterStatus.value && row.status !== filterStatus.value) return false;
    if (filterKind.value && row.kind !== filterKind.value) return false;
    return true;
  }),
);

const stats = computed(() => ({
  armed: rows.value.filter((row) => row.status === "ARMED").length,
  triggered: rows.value.filter((row) => row.status === "TRIGGERED" || row.status === "EXECUTING").length,
  closed: rows.value.filter((row) => row.status === "FILLED").length,
  failed: rows.value.filter((row) => row.status === "REJECTED").length,
}));

const form = reactive({
  contract: "",
  position_direction: "LONG" as "LONG" | "SHORT",
  kind: "STOP_LOSS" as ProtectiveKind,
  trigger_price: null as number | null,
  quantity: 1,
  trailing_mode: "NONE" as TrailingMode,
  trail_distance: null as number | null,
});
const editForm = reactive({
  trigger_price: null as number | null,
  quantity: 1,
  trailing_mode: "NONE" as TrailingMode,
  trail_distance: null as number | null,
});

function formatTime(value: string | null): string {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function accountName(id: number): string {
  // V18：不展示内部账号 ID；列表尚未加载时给可读兜底。
  return accounts.accounts.find((item) => item.id === id)?.name ?? "未知账号";
}

function statusLabel(status: ProtectiveStatus): string {
  return statusOptions.find((item) => item.value === status)?.label ?? status;
}

function statusType(status: ProtectiveStatus): "default" | "success" | "warning" | "error" | "info" {
  switch (status) {
    case "ARMED":
      return "info";
    case "TRIGGERED":
    case "EXECUTING":
      return "warning";
    case "FILLED":
      return "success";
    case "REJECTED":
      return "error";
    default:
      return "default";
  }
}

function kindLabel(kind: ProtectiveKind): string {
  return kind === "STOP_LOSS" ? "止损" : "止盈";
}

function directionLabel(direction: string): string {
  return direction === "LONG" ? "多" : "空";
}

function trailingLabel(row: ProtectiveOrderView): string {
  if (row.trailing_mode === "NONE") return "—";
  if (row.trailing_mode === "PERCENT") return `${row.trail_distance ?? "—"}%`;
  return `${row.trail_distance ?? "—"} tick`;
}

async function refresh() {
  loading.value = true;
  error.value = null;
  if (!accounts.loaded) await accounts.load();
  if (accounts.error) {
    rows.value = [];
    error.value = `交易账号加载失败：${accounts.error}`;
    loading.value = false;
    return;
  }
  const accountId = accounts.activeId;
  // W3-06：无激活账号不发列表请求，直接空态（不得回退 accounts[0]）。
  if (accountId === null) {
    rows.value = [];
    loading.value = false;
    return;
  }
  try {
    rows.value = (await protectiveOrdersApi.list({ account_id: accountId })).protective_orders;
  } catch (e) {
    // W3-03：失败不静默保留旧数据，清空并展示错误 + 重试。
    rows.value = [];
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

function onAccountChanged() {
  // 切换瞬间清空旧账号行，再按新 activeId 拉取。
  rows.value = [];
  showCreate.value = false;
  showEdit.value = false;
  error.value = null;
  void refresh();
}

function openCreate() {
  error.value = null;
  if (activeId.value === null) {
    error.value = "未激活交易账号，无法创建保护单";
    return;
  }
  Object.assign(form, {
    contract: "",
    position_direction: "LONG",
    kind: "STOP_LOSS",
    trigger_price: null,
    quantity: 1,
    trailing_mode: "NONE",
    trail_distance: null,
  });
  showCreate.value = true;
}

async function submitCreate() {
  error.value = null;
  // W3-06：创建请求必须绑定当前激活账号，不允许手动切到其他账号。
  const accountId = activeId.value;
  if (accountId === null) {
    error.value = "未激活交易账号，无法创建保护单";
    return;
  }
  if (!form.contract.trim()) {
    error.value = "请填写合约";
    return;
  }
  if (!form.trigger_price || form.trigger_price <= 0 || form.quantity <= 0) {
    error.value = "触发价和数量必须为正";
    return;
  }
  if (form.trailing_mode !== "NONE" && form.kind !== "STOP_LOSS") {
    error.value = "移动止损只能用于止损";
    return;
  }
  if (form.trailing_mode !== "NONE" && (!form.trail_distance || form.trail_distance <= 0)) {
    error.value = "请填写移动止损距离";
    return;
  }
  saving.value = true;
  try {
    const payload: ProtectiveCreatePayload = {
      account_id: accountId,
      contract: form.contract.trim(),
      position_direction: form.position_direction,
      kind: form.kind,
      trigger_price: String(form.trigger_price),
      quantity: String(form.quantity),
      trailing_mode: form.trailing_mode,
      trail_distance: form.trailing_mode === "NONE" ? null : String(form.trail_distance),
    };
    await protectiveOrdersApi.create(payload);
    showCreate.value = false;
    message.success("保护单已创建");
    await refresh();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    saving.value = false;
  }
}

function openEdit(row: ProtectiveOrderView) {
  editing.value = row;
  Object.assign(editForm, {
    trigger_price: Number(row.trigger_price),
    quantity: Number(row.quantity),
    trailing_mode: row.trailing_mode === "ATR" ? "NONE" : row.trailing_mode,
    trail_distance: row.trail_distance === null ? null : Number(row.trail_distance),
  });
  error.value = null;
  showEdit.value = true;
}

async function submitEdit() {
  if (!editing.value) return;
  error.value = null;
  if (!editForm.trigger_price || editForm.trigger_price <= 0 || editForm.quantity <= 0) {
    error.value = "触发价和数量必须为正";
    return;
  }
  if (editForm.trailing_mode !== "NONE" && (!editForm.trail_distance || editForm.trail_distance <= 0)) {
    error.value = "请填写移动止损距离";
    return;
  }
  saving.value = true;
  try {
    await protectiveOrdersApi.update(editing.value.id, {
      trigger_price: String(editForm.trigger_price),
      quantity: String(editForm.quantity),
      trailing_mode: editForm.trailing_mode,
      trail_distance: editForm.trailing_mode === "NONE" ? null : String(editForm.trail_distance),
    });
    showEdit.value = false;
    message.success("保护单已更新");
    await refresh();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    saving.value = false;
  }
}

async function cancel(row: ProtectiveOrderView) {
  if (!window.confirm(`撤销 ${row.contract} 的${kindLabel(row.kind)}保护单？`)) return;
  error.value = null;
  try {
    await protectiveOrdersApi.cancel(row.id);
    message.success("已撤销");
    await refresh();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

onMounted(() => {
  void refresh();
  window.addEventListener("trade-account-changed", onAccountChanged);
});
onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
});
</script>

<template>
  <n-spin :show="loading">
    <div class="protective-page">
      <div class="page-head">
        <div>
          <div class="page-title">保护单</div>
          <div class="page-sub">止损 / 止盈 / 移动止损 · 只减仓 · OCO · 账户与策略实例隔离</div>
        </div>
        <n-space>
          <n-button size="small" @click="refresh">刷新</n-button>
          <n-button
            size="small"
            type="primary"
            data-testid="protective-create"
            :disabled="activeId === null"
            :title="activeId === null ? '未激活交易账号' : '为当前激活账号创建保护单'"
            @click="openCreate"
          >
            新建保护单
          </n-button>
        </n-space>
      </div>

      <n-alert v-if="error" type="error" closable class="page-alert" data-testid="protective-error" @close="error = null">
        <div class="alert-row">
          <span>{{ errorText(error) }}</span>
          <n-button size="tiny" tertiary data-testid="protective-retry" @click="refresh">重试</n-button>
        </div>
      </n-alert>

      <div class="metrics">
        <div class="metric"><div class="metric-label">保护中</div><div class="metric-value num">{{ activeId === null ? "--" : stats.armed }}</div></div>
        <div class="metric"><div class="metric-label">执行中</div><div class="metric-value num warn">{{ activeId === null ? "--" : stats.triggered }}</div></div>
        <div class="metric"><div class="metric-label">已平仓</div><div class="metric-value num up">{{ activeId === null ? "--" : stats.closed }}</div></div>
        <div class="metric"><div class="metric-label">失败</div><div class="metric-value num down">{{ activeId === null ? "--" : stats.failed }}</div></div>
      </div>

      <n-card size="small" class="list-card">
        <div class="filters">
          <n-select v-model:value="filterStatus" :options="statusOptions" placeholder="全部状态" clearable style="width: 140px" />
          <n-select v-model:value="filterKind" :options="kindOptions" placeholder="全部类型" clearable style="width: 120px" />
          <span class="filter-note">共 {{ filtered.length }} 条</span>
        </div>

        <div v-if="noActiveAccount" class="empty-block" data-testid="no-active-account">
          <n-empty description="未激活交易账号，无法查看或创建保护单">
            <template #extra>
              <n-button size="small" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
            </template>
          </n-empty>
        </div>
        <div v-else-if="filtered.length === 0" class="empty-block">
          <n-empty description="暂无保护单" />
        </div>
        <div v-else class="table-wrap">
          <table class="po-table">
            <thead>
              <tr>
                <th>状态</th>
                <th>合约 / 账号</th>
                <th>方向</th>
                <th>类型</th>
                <th>触发条件</th>
                <th>数量</th>
                <th>移动止损</th>
                <th>来源</th>
                <th>创建时间</th>
                <th class="actions">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in filtered" :key="row.id" data-testid="protective-row">
                <td>
                  <n-tag size="small" :bordered="false" :type="statusType(row.status)">
                    {{ statusLabel(row.status) }}
                  </n-tag>
                </td>
                <td>
                  <div class="contract">{{ row.contract }}</div>
                  <div class="dim">{{ accountName(row.account_id) }}</div>
                </td>
                <td><span :class="row.position_direction === 'LONG' ? 'up' : 'down'">{{ directionLabel(row.position_direction) }}</span></td>
                <td>
                  <n-tag size="small" :bordered="false" :type="row.kind === 'STOP_LOSS' ? 'warning' : 'success'">
                    {{ kindLabel(row.kind) }}
                  </n-tag>
                </td>
                <td class="num">
                  最新 {{ row.trigger_when === "LTE" ? "≤" : "≥" }} {{ row.trigger_price }}
                  <span v-if="row.trail_reference" class="dim"> / 参考 {{ row.trail_reference }}</span>
                </td>
                <td class="num">{{ row.quantity }}</td>
                <td>{{ trailingLabel(row) }}</td>
                <td class="dim">
                  {{ row.instance_id ? `策略 ${row.instance_id}` : "手动" }}
                  <div v-if="row.oco_group" class="dim">OCO</div>
                </td>
                <td class="dim">{{ formatTime(row.created_at) }}</td>
                <td class="actions">
                  <n-space :size="4" justify="end">
                    <n-button v-if="row.status === 'ARMED'" size="tiny" @click="openEdit(row)">编辑</n-button>
                    <n-button v-if="row.status === 'ARMED'" size="tiny" type="error" tertiary @click="cancel(row)">撤销</n-button>
                    <span v-if="row.error" class="error-hint" :title="row.error">失败信息</span>
                  </n-space>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </n-card>

      <n-modal v-model:show="showCreate" preset="card" title="新建保护单" class="modal-card">
        <n-form label-placement="top" size="small">
          <n-form-item label="交易账号">
            <span class="account-fixed" data-testid="protective-create-account">
              {{ activeAccount?.name ?? "未激活交易账号" }}
            </span>
          </n-form-item>
          <div class="form-grid">
            <n-form-item label="合约">
              <n-input v-model:value="form.contract" placeholder="如 rb2701" />
            </n-form-item>
            <n-form-item label="持仓方向">
              <n-select v-model:value="form.position_direction" :options="directionOptions" />
            </n-form-item>
            <n-form-item label="类型">
              <n-select v-model:value="form.kind" :options="kindOptions" />
            </n-form-item>
            <n-form-item label="触发价">
              <n-input-number v-model:value="form.trigger_price" :min="0" :step="1" style="width: 100%" placeholder="触发价格" />
            </n-form-item>
            <n-form-item label="数量（手）">
              <n-input-number v-model:value="form.quantity" :min="1" style="width: 100%" />
            </n-form-item>
            <n-form-item label="移动止损">
              <n-select v-model:value="form.trailing_mode" :options="trailingOptions" :disabled="form.kind !== 'STOP_LOSS'" />
            </n-form-item>
            <n-form-item v-if="form.trailing_mode !== 'NONE'" label="移动距离">
              <n-input-number v-model:value="form.trail_distance" :min="0" :step="1" style="width: 100%" placeholder="tick 或百分比" />
            </n-form-item>
          </div>
          <div class="hint">止损/止盈只能减少持仓；移动止损只支持止损，且只朝有利方向移动。</div>
        </n-form>
        <template #footer>
          <n-space justify="end">
            <n-button @click="showCreate = false">取消</n-button>
            <n-button type="primary" :loading="saving" @click="submitCreate">创建</n-button>
          </n-space>
        </template>
      </n-modal>

      <n-modal v-model:show="showEdit" preset="card" title="编辑保护单" class="modal-card">
        <n-form label-placement="top" size="small">
          <div class="form-grid">
            <n-form-item label="触发价">
              <n-input-number v-model:value="editForm.trigger_price" :min="0" :step="1" style="width: 100%" />
            </n-form-item>
            <n-form-item label="数量（手）">
              <n-input-number v-model:value="editForm.quantity" :min="1" style="width: 100%" />
            </n-form-item>
            <n-form-item label="移动止损">
              <n-select
                v-model:value="editForm.trailing_mode"
                :options="trailingOptions"
                :disabled="editing?.kind !== 'STOP_LOSS'"
              />
            </n-form-item>
            <n-form-item v-if="editForm.trailing_mode !== 'NONE'" label="移动距离">
              <n-input-number v-model:value="editForm.trail_distance" :min="0" :step="1" style="width: 100%" />
            </n-form-item>
          </div>
          <div class="hint">已触发或已撤销的保护单不能修改。</div>
        </n-form>
        <template #footer>
          <n-space justify="end">
            <n-button @click="showEdit = false">取消</n-button>
            <n-button type="primary" :loading="saving" @click="submitEdit">保存</n-button>
          </n-space>
        </template>
      </n-modal>
    </div>
  </n-spin>
</template>

<style scoped>
.protective-page { padding: 4px 0 24px; }
.page-head { display: flex; align-items: flex-end; justify-content: space-between; margin-bottom: 12px; }
.page-title { font-size: 18px; font-weight: 600; }
.page-sub { margin-top: 4px; font-size: 12px; color: var(--text-tertiary); }
.page-alert { margin-bottom: 10px; }
.alert-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.account-fixed { font-size: 13px; color: var(--text-primary); }
.metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-bottom: 12px; }
.metric { padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-surface); }
.metric-label { font-size: 11px; color: var(--text-tertiary); }
.metric-value { margin-top: 4px; font-size: 18px; font-weight: 600; }
.metric-value.warn { color: var(--warn); }
.metric-value.up { color: var(--up); }
.metric-value.down { color: var(--down); }
.list-card { min-height: 400px; }
.filters { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.filter-note { margin-left: auto; color: var(--text-tertiary); font-size: 12px; }
.table-wrap { overflow-x: auto; }
.po-table { width: 100%; border-collapse: collapse; font-size: 12px; min-width: 900px; }
.po-table th, .po-table td { padding: 10px 8px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }
.po-table th { color: var(--text-secondary); font-weight: 500; font-size: 11px; white-space: nowrap; }
.po-table tbody tr:hover { background: var(--bg-hover); }
.po-table .actions { text-align: right; white-space: nowrap; }
.contract { font-weight: 600; }
.dim { color: var(--text-tertiary); font-size: 11px; margin-top: 2px; }
.up { color: var(--up); }
.down { color: var(--down); }
.error-hint { color: var(--down); font-size: 11px; cursor: help; }
.empty-block { padding: 48px 0; }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0 12px; }
.hint { color: var(--text-tertiary); font-size: 11px; line-height: 1.6; }
.modal-card { width: 620px; max-width: 94vw; }
@media (max-width: 760px) {
  .page-head { align-items: flex-start; gap: 8px; flex-direction: column; }
  .metrics { grid-template-columns: repeat(2, 1fr); }
  .form-grid { grid-template-columns: 1fr; }
}
</style>
