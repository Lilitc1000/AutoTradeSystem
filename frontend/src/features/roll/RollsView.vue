<script setup lang="ts">
/** 换月计划（Wave RC-H，设计 §14.4）：列表 / 详情抽屉 / 重试 / 人工解决 / 取消 / 手工预检。
 *
 *  边界：
 *  - 页面只读当前激活账号的计划（`GET /api/rolls?account_id=&status=`）；查看他人 owner
 *    时按现有只读约定不提供读写（后端仍兜底 403 ROLL_FORBIDDEN）。
 *  - `dry_run=true` 只做预检（无副作用），真实创建必须二次确认，且文案明确
 *    “只生成计划，不在收盘后下单”（执行由 trade_gateway 在目标 bar 完成）。
 *  - 409 预检阻断：主文案走 `errorText`，阻断原因从 `context.reasons` 翻译成中文；
 *    **不得**把 `{detail:{code,...}}` 原始 JSON 直接展示给用户。
 *  - 写操作后必须刷新列表与详情（状态机可能已被执行器推进）。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import {
  auditActionText,
  blockedReasonList,
  parseRollErrorDetail,
  reasonText,
  riskRuleText,
  rollsApi,
  type RollLegStatus,
  type RollPlanView,
  type RollPreviewView,
  type RollCreateResult,
} from "../../api/rolls";
import OrderConfirmModal from "../../components/OrderConfirmModal.vue";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import { useOwnerScopeStore } from "../../stores/ownerScope";
import { errorText } from "../../lib/errors";
import { fmt } from "../../lib/format";

const message = useMessage();
const route = useRoute();
const accounts = useTradeAccountsStore();
const ownerScope = useOwnerScopeStore();

/** 查看他人 owner：只读约束沿用保护单页（后端仍兜底）。 */
const readOnly = computed(() => ownerScope.viewingOther);
const activeId = computed(() => accounts.activeId);
const noActiveAccount = computed(
  () => !readOnly.value && accounts.loaded && accounts.activeId === null,
);

const rows = ref<RollPlanView[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
const filterStatus = ref<string | null>(null);
const lastUpdatedAt = ref<string | null>(null);
/** 账号切换/筛选并发：旧响应绝不写回新作用域。 */
let _listSeq = 0;
let _poll: ReturnType<typeof setInterval> | null = null;

const STATUS_OPTIONS = [
  { label: "已检测", value: "DETECTED" },
  { label: "预检阻断", value: "PRECHECK_BLOCKED" },
  { label: "预检通过", value: "PRECHECK_OK" },
  { label: "等待执行 bar", value: "WAITING_EXEC_BAR" },
  { label: "保护单撤销中", value: "PROTECTIVE_SUSPENDING" },
  { label: "平旧已提交", value: "CLOSE_SUBMITTED" },
  { label: "平旧部分成交", value: "CLOSE_PARTIAL" },
  { label: "平旧完成", value: "CLOSE_FILLED" },
  { label: "开新已提交", value: "OPEN_SUBMITTED" },
  { label: "开新部分成交", value: "OPEN_PARTIAL" },
  { label: "开新完成", value: "OPEN_FILLED" },
  { label: "保护单重建中", value: "PROTECTIVE_REBUILDING" },
  { label: "保护单已重建", value: "PROTECTIVE_REBUILT" },
  { label: "已完成", value: "COMPLETED" },
  { label: "需人工处理", value: "MANUAL_REQUIRED" },
  { label: "已取消", value: "CANCELLED" },
  { label: "等待重试", value: "RETRY_WAIT" },
];

const STATUS_LABELS: Record<string, string> = Object.fromEntries(
  STATUS_OPTIONS.map((item) => [item.value, item.label]),
);
const LEG_TYPE_LABELS: Record<string, string> = {
  CLOSE_OLD: "平旧",
  OPEN_NEW: "开新",
  PROTECTIVE_CANCEL: "撤销保护单",
  PROTECTIVE_REBUILD: "重建保护单",
};
const LEG_STATUS_LABELS: Record<string, string> = {
  PENDING: "待执行",
  SUBMITTED: "已提交",
  PARTIAL: "部分成交",
  FILLED: "已成交",
  REJECTED: "已拒绝",
  CANCELLED: "已撤销",
  FAILED: "失败",
};
const LEG_GROUP_LABELS: Record<string, string> = {
  STRATEGY: "策略仓",
  MANUAL: "手工/系统外仓",
};
const TRIGGER_LABELS: Record<string, string> = {
  validated_event: "16:30 换月事件",
  manual: "手工创建",
  backtest: "回测",
};
const OWNERSHIP_LABELS: Record<string, string> = {
  STRATEGY: "策略",
  MANUAL: "手工",
  MIXED: "策略+手工",
};
const COST_SOURCE_LABELS: Record<string, string> = {
  OWNERSHIP: "策略归属",
  TRADES: "成交记录",
  BROKER_AVG: "柜台均价",
};
const RUNNING_STATUSES = new Set([
  "PROTECTIVE_SUSPENDING",
  "CLOSE_SUBMITTED",
  "CLOSE_PARTIAL",
  "CLOSE_FILLED",
  "OPEN_SUBMITTED",
  "OPEN_PARTIAL",
  "OPEN_FILLED",
  "PROTECTIVE_REBUILDING",
  "PROTECTIVE_REBUILT",
]);
const CANCELLABLE_STATUSES = new Set(["DETECTED", "PRECHECK_OK", "WAITING_EXEC_BAR"]);

const filteredCount = computed(() => rows.value.length);
/** 只读 owner/无激活账号时统计不显示 0（0 会被误读为“没有计划”）。 */
const showStats = computed(() => !readOnly.value && activeId.value !== null);
/** 六卡互斥分类，合计严格等于 rows.length；未知状态归入「其他」。 */
const stats = computed(() => {
  const counts = {
    waiting: 0,
    retry: 0,
    running: 0,
    manual: 0,
    completed: 0,
    other: 0,
  };
  for (const row of rows.value) {
    if (["DETECTED", "PRECHECK_OK", "WAITING_EXEC_BAR"].includes(row.status)) {
      counts.waiting += 1;
    } else if (row.status === "RETRY_WAIT") {
      counts.retry += 1;
    } else if (RUNNING_STATUSES.has(row.status)) {
      counts.running += 1;
    } else if (row.status === "MANUAL_REQUIRED" || row.status === "PRECHECK_BLOCKED") {
      counts.manual += 1;
    } else if (row.status === "COMPLETED") {
      counts.completed += 1;
    } else {
      counts.other += 1;
    }
  }
  return counts;
});

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

function formatTime(value: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? `未知（${status}）`;
}

function statusType(
  status: string,
): "default" | "success" | "warning" | "error" | "info" {
  if (status === "COMPLETED") return "success";
  if (status === "MANUAL_REQUIRED" || status === "PRECHECK_BLOCKED") return "error";
  if (status === "CANCELLED") return "default";
  if (status === "WAITING_EXEC_BAR" || status === "RETRY_WAIT") return "info";
  if (RUNNING_STATUSES.has(status)) return "warning";
  // 后端新增状态：显示“未知（CODE）”并使用次级色，不冒充已知语义。
  return STATUS_LABELS[status] !== undefined ? "info" : "default";
}

function directionLabel(direction: string): string {
  return direction === "LONG" ? "多" : "空";
}

function triggerLabel(trigger: string): string {
  return TRIGGER_LABELS[trigger] ?? trigger;
}

function ownershipLabel(kind: string): string {
  return OWNERSHIP_LABELS[kind] ?? kind;
}

function legTypeLabel(type: string): string {
  return LEG_TYPE_LABELS[type] ?? type;
}

function legGroupLabel(group: string): string {
  return LEG_GROUP_LABELS[group] ?? group;
}

function legStatusLabel(status: RollLegStatus | string): string {
  return LEG_STATUS_LABELS[status] ?? `未知（${status}）`;
}

function legStatusType(
  status: RollLegStatus | string,
): "default" | "success" | "warning" | "error" | "info" {
  if (status === "FILLED") return "success";
  if (status === "REJECTED" || status === "FAILED") return "error";
  if (status === "PARTIAL" || status === "SUBMITTED") return "warning";
  return "default";
}

function isNotApplicable(value: string | null | undefined): boolean {
  return !value || value === "NOT_APPLICABLE";
}

/** 后端无基准价显式返回 NOT_APPLICABLE：页面显示“不适用”，不得显示 0。 */
function costSourceText(value: string | null | undefined): string {
  if (isNotApplicable(value)) return "不适用";
  return COST_SOURCE_LABELS[value as string] ?? (value as string);
}

function costPriceText(value: string | null | undefined): string {
  return isNotApplicable(value) ? "不适用" : String(value);
}

function accountName(accountId: number): string {
  return accounts.accounts.find((item) => item.id === accountId)?.name ?? `#${accountId}`;
}

/** last_error 是分号分隔的原因码，翻译后展示；未知码原样保留便于运维。 */
function lastErrorText(row: RollPlanView): string {
  if (!row.last_error) return "—";
  return row.last_error
    .split(";")
    .map((item) => item.trim())
    .filter(Boolean)
    .map(reasonText)
    .join("；");
}

/** 审计/风险 detail 是 JSON 对象：只提取可读字符串，正文绝不展示原始 JSON。 */
function detailSummary(detail: unknown): string | null {
  if (typeof detail === "string") return detail || null;
  if (!detail || typeof detail !== "object") return null;
  const record = detail as Record<string, unknown>;
  for (const key of ["reason", "message", "detail", "error", "note"]) {
    const value = record[key];
    if (typeof value === "string" && value.trim()) return value;
  }
  return null;
}

async function refresh(silent = false): Promise<void> {
  const seq = ++_listSeq;
  if (!silent) {
    loading.value = true;
    error.value = null;
  }
  if (!accounts.loaded) await accounts.load();
  if (seq !== _listSeq) return;
  if (accounts.error) {
    rows.value = [];
    error.value = `交易账号加载失败：${errorText(accounts.error)}`;
    loading.value = false;
    return;
  }
  const accountId = accounts.activeId;
  // 查看他人 owner 不提供换月读写；本人无激活账号进入空态。
  if (readOnly.value || accountId === null) {
    rows.value = [];
    if (!silent) loading.value = false;
    return;
  }
  try {
    const list = await rollsApi.list({
      account_id: accountId,
      status: filterStatus.value,
    });
    if (seq !== _listSeq || accounts.activeId !== accountId || readOnly.value) return;
    rows.value = list.rolls;
    lastUpdatedAt.value = new Date().toISOString();
  } catch (e) {
    if (seq !== _listSeq || accounts.activeId !== accountId) return;
    if (!silent) rows.value = [];
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    if (seq === _listSeq && accounts.activeId === accountId && !silent) {
      loading.value = false;
    }
  }
}

function onAccountChanged(): void {
  _listSeq += 1;
  rows.value = [];
  error.value = null;
  lastUpdatedAt.value = null;
  showDetail.value = false;
  clearDetail();
  showAction.value = false;
  actionTarget.value = null;
  showCreate.value = false;
  preview.value = null;
  createResult.value = null;
  blockedReasons.value = [];
  formError.value = null;
  void refresh();
}

// ---- 详情抽屉 -----------------------------------------------------------
/** 抽屉宽度：640 上限 + 94vw 降级（窄屏不溢出；腿表在内部 table-wrap 横滚）。 */
const viewportWidth = ref(window.innerWidth);
const drawerWidth = computed(() => Math.min(640, Math.floor(viewportWidth.value * 0.94)));
const showDetail = ref(false);
const detail = ref<RollPlanView | null>(null);
const detailLoading = ref(false);
const detailError = ref<string | null>(null);
const activePlanId = ref<string | null>(null);
let _detailSeq = 0;

const detailTitle = computed(() =>
  detail.value ? `换月计划 · ${detail.value.symbol}` : "换月计划详情",
);
const detailLegs = computed(() => detail.value?.legs ?? []);
const detailEvents = computed(() => detail.value?.events ?? []);
const detailRisks = computed(() => detail.value?.risks ?? []);

function onViewportResize(): void {
  viewportWidth.value = window.innerWidth;
}

function clearDetail(): void {
  _detailSeq += 1;
  detail.value = null;
  detailError.value = null;
  detailLoading.value = false;
  activePlanId.value = null;
}

async function loadDetail(planId: string): Promise<void> {
  const seq = ++_detailSeq;
  detailLoading.value = true;
  detailError.value = null;
  try {
    const view = await rollsApi.detail(planId);
    if (seq !== _detailSeq || activePlanId.value !== planId) return;
    detail.value = view;
  } catch (e) {
    if (seq !== _detailSeq) return;
    detailError.value = e instanceof Error ? e.message : String(e);
  } finally {
    if (seq === _detailSeq) detailLoading.value = false;
  }
}

function openDetail(row: RollPlanView): void {
  openDetailById(row.plan_id);
}

/** 深链（保护单/策略/持仓标记跳转）：列表未加载也可直接按 id 拉详情；权限由后端兜底。 */
function openDetailById(planId: string): void {
  activePlanId.value = planId;
  detail.value = null;
  showDetail.value = true;
  void loadDetail(planId);
}

/** `?plan_id=` 只在首次/变化时消费一次，避免 15s 刷新把用户关掉的抽屉又打开。 */
let _queryConsumed: string | null = null;
function applyQueryPlan(): void {
  const raw = route.query.plan_id;
  const planId = (Array.isArray(raw) ? raw[0] : raw) ?? "";
  if (!planId) {
    _queryConsumed = null;
    return;
  }
  if (_queryConsumed === planId) return;
  _queryConsumed = planId;
  openDetailById(planId);
}

async function reloadDetailIfOpen(): Promise<void> {
  const planId = activePlanId.value;
  if (!planId || !showDetail.value) return;
  await loadDetail(planId);
}

// ---- 操作（重试 / 人工解决 / 取消）-------------------------------------
type ActionKind = "retry" | "resolve" | "cancel";

const showAction = ref(false);
const actionKind = ref<ActionKind>("retry");
const actionTarget = ref<RollPlanView | null>(null);
const actionReason = ref("");
const actionError = ref<string | null>(null);
const actionSubmitting = ref(false);

const actionMeta = computed(() => {
  switch (actionKind.value) {
    case "resolve":
      return {
        title: "人工确认已线下处理",
        hint: "仅 MANUAL_REQUIRED 计划可操作；原因必填，会写入审计。确认后计划保持需人工处理终态。",
        positive: "确认已处理",
      };
    case "cancel":
      return {
        title: "取消换月计划",
        hint: "仅尚未提交平旧、无成交的计划可取消；取消原因可选，会写入审计。",
        positive: "确认取消",
      };
    default:
      return {
        title: "重试换月计划",
        hint: "仅需人工处理/等待重试的计划可重试；从最早未完成的腿继续。零腿计划不能重试。",
        positive: "确认重试",
      };
  }
});
const actionReasonRequired = computed(() => actionKind.value === "resolve");

function canRetry(row: RollPlanView): boolean {
  return !readOnly.value && (row.status === "MANUAL_REQUIRED" || row.status === "RETRY_WAIT");
}

function canResolve(row: RollPlanView): boolean {
  return !readOnly.value && row.status === "MANUAL_REQUIRED";
}

function canCancel(row: RollPlanView): boolean {
  return !readOnly.value && CANCELLABLE_STATUSES.has(row.status);
}

function openAction(kind: ActionKind, row: RollPlanView): void {
  if (readOnly.value) return;
  if (kind === "retry" && !canRetry(row)) return;
  if (kind === "resolve" && !canResolve(row)) return;
  if (kind === "cancel" && !canCancel(row)) return;
  actionKind.value = kind;
  actionTarget.value = row;
  actionReason.value = "";
  actionError.value = null;
  showAction.value = true;
}

async function submitAction(): Promise<void> {
  if (actionSubmitting.value) return;
  const row = actionTarget.value;
  if (!row) return;
  const reason = actionReason.value.trim();
  if (actionReasonRequired.value && !reason) {
    actionError.value = "请填写人工解决原因（必填）";
    return;
  }
  actionSubmitting.value = true;
  actionError.value = null;
  try {
    if (actionKind.value === "retry") {
      await rollsApi.retry(row.plan_id, { reason });
      message.success("已提交重试");
    } else if (actionKind.value === "resolve") {
      await rollsApi.manualResolve(row.plan_id, reason);
      message.success("已记录人工处理结果");
    } else {
      await rollsApi.cancel(row.plan_id, { reason });
      message.success("已取消换月计划");
    }
    showAction.value = false;
    actionTarget.value = null;
    await refresh();
    await reloadDetailIfOpen();
  } catch (e) {
    // 失败提示留在弹窗内；同时刷新读取真实状态（F-30）。
    actionError.value = errorText(e);
    await refresh(true);
    await reloadDetailIfOpen();
  } finally {
    actionSubmitting.value = false;
  }
}

// ---- 手工预检 / 创建 ----------------------------------------------------
const showCreate = ref(false);
const formAccountId = ref<number | null>(null);
const formSymbol = ref("");
const formOld = ref("");
const formNew = ref("");
const dryRun = ref(true);
const formError = ref<string | null>(null);
const formSubmitting = ref(false);
const preview = ref<RollPreviewView | null>(null);
const createResult = ref<RollCreateResult | null>(null);
const blockedReasons = ref<string[]>([]);
const showCreateConfirm = ref(false);

const formAccountName = computed(() =>
  formAccountId.value === null ? "当前激活账号" : accountName(formAccountId.value),
);

function resetForm(): void {
  formAccountId.value = activeId.value;
  formSymbol.value = "";
  formOld.value = "";
  formNew.value = "";
  dryRun.value = true;
  formError.value = null;
  preview.value = null;
  createResult.value = null;
  blockedReasons.value = [];
}

function openCreate(): void {
  if (readOnly.value) {
    error.value = "正在只读查看他人账号，不能预检或创建换月计划";
    return;
  }
  if (activeId.value === null) {
    error.value = "未激活交易账号，无法预检或创建换月计划";
    return;
  }
  resetForm();
  showCreate.value = true;
}

function _validateForm(): {
  account_id: number;
  symbol: string;
  old_contract: string;
  new_contract: string;
} | null {
  formError.value = null;
  blockedReasons.value = [];
  const accountId = formAccountId.value;
  const symbol = formSymbol.value.trim();
  const oldContract = formOld.value.trim();
  const newContract = formNew.value.trim();
  if (accountId === null) {
    formError.value = "请先激活交易账号";
    return null;
  }
  if (!symbol || !oldContract || !newContract) {
    formError.value = "品种、旧合约、新合约均为必填";
    return null;
  }
  if (oldContract === newContract) {
    formError.value = "旧合约与新合约不能相同";
    return null;
  }
  return { account_id: accountId, symbol, old_contract: oldContract, new_contract: newContract };
}

function _recordBlocked(e: unknown): void {
  formError.value = errorText(e);
  const detail = parseRollErrorDetail(e);
  const reasons = blockedReasonList(e);
  // 非预检阻断的失败不必展开原因列表；只有 409 阻断需要给用户可操作的中文原因。
  blockedReasons.value =
    detail.code === "ROLL_PRECHECK_BLOCKED" || reasons.length > 1
      ? reasons.map(reasonText)
      : [];
}

async function submitPreview(): Promise<void> {
  if (formSubmitting.value) return;
  const payload = _validateForm();
  if (!payload) return;
  formSubmitting.value = true;
  preview.value = null;
  createResult.value = null;
  try {
    const result = await rollsApi.create({ ...payload, dry_run: true });
    if (result.dry_run) {
      preview.value = result;
      const ok = result.executable && !result.manual_required;
      if (ok) message.success("预检通过，未创建计划");
      else message.warning("预检完成但不可直接执行，未创建计划");
    }
  } catch (e) {
    _recordBlocked(e);
  } finally {
    formSubmitting.value = false;
  }
}

function requestCreate(): void {
  if (formSubmitting.value) return;
  const payload = _validateForm();
  if (!payload) return;
  showCreateConfirm.value = true;
}

async function confirmCreate(): Promise<void> {
  if (formSubmitting.value) return;
  const payload = _validateForm();
  if (!payload) {
    showCreateConfirm.value = false;
    return;
  }
  formSubmitting.value = true;
  try {
    const result = await rollsApi.create({ ...payload, dry_run: false });
    if (!result.dry_run) {
      createResult.value = result;
      preview.value = null;
      message.success(result.reused ? "已复用现有换月计划" : "已创建换月计划");
    }
    showCreateConfirm.value = false;
    await refresh();
  } catch (e) {
    // 阻断/失败回落到创建弹窗展示（含中文阻断原因），不在确认框里丢错误。
    showCreateConfirm.value = false;
    _recordBlocked(e);
  } finally {
    formSubmitting.value = false;
  }
}

function cancelCreate(): void {
  if (formSubmitting.value) return;
  showCreateConfirm.value = false;
}

watch(filterStatus, () => {
  void refresh();
});

watch(
  () => ownerScope.ownerId,
  () => onAccountChanged(),
);

watch(
  () => route.query.plan_id,
  () => applyQueryPlan(),
);

onMounted(() => {
  void refresh().then(() => applyQueryPlan());
  window.addEventListener("trade-account-changed", onAccountChanged);
  window.addEventListener("resize", onViewportResize);
  // 执行器会在目标 bar 推进状态；15s 静默刷新，不每周期闪 loading（F-26）。
  _poll = setInterval(() => void refresh(true), 15_000);
});

onUnmounted(() => {
  _listSeq += 1;
  _detailSeq += 1;
  window.removeEventListener("trade-account-changed", onAccountChanged);
  window.removeEventListener("resize", onViewportResize);
  if (_poll !== null) {
    clearInterval(_poll);
    _poll = null;
  }
});
</script>

<template>
  <n-spin :show="loading">
    <div class="rolls-page">
      <div class="page-head">
        <div>
          <div class="page-title">换月</div>
          <div class="page-sub">
            主力切换自动移仓 · 先平旧后开新 · 目标执行 bar · 仅生成计划，不追价
          </div>
        </div>
        <n-space>
          <span v-if="lastUpdatedAt" class="updated-at num">
            更新于 {{ formatTime(lastUpdatedAt) }}
          </span>
          <n-button size="small" data-testid="rolls-refresh" @click="refresh()">刷新</n-button>
          <n-button
            size="small"
            type="primary"
            data-testid="rolls-open-create"
            :disabled="readOnly || activeId === null || Boolean(error)"
            :title="readOnly ? '只读查看他人账号，不能创建' : activeId === null ? '未激活交易账号' : error ? '加载失败，请先重试' : '手工预检/创建换月计划'"
            @click="openCreate"
          >
            预检 / 创建计划
          </n-button>
        </n-space>
      </div>

      <n-alert
        v-if="readOnly"
        type="info"
        :bordered="false"
        class="page-alert"
        data-testid="rolls-owner-readonly"
      >
        正在查看 {{ ownerScope.ownerName ?? "他人账号" }}（只读）：换月计划按交易账号展示，
        请返回我的账号后操作。
      </n-alert>

      <!-- 加载失败必须常驻可重试：可关闭会让 rows 为空时误落空态并露出创建入口。 -->
      <n-alert
        v-if="error"
        type="error"
        class="page-alert"
        data-testid="rolls-error"
      >
        <div class="alert-row">
          <span>{{ errorText(error) }}</span>
          <n-button size="tiny" tertiary data-testid="rolls-retry" @click="refresh()">重试</n-button>
        </div>
      </n-alert>

      <div class="metrics">
        <div class="metric">
          <div class="metric-label">等待执行</div>
          <div class="metric-value num">{{ showStats ? stats.waiting : "--" }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">等待重试</div>
          <div class="metric-value num warn">{{ showStats ? stats.retry : "--" }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">执行中</div>
          <div class="metric-value num warn">{{ showStats ? stats.running : "--" }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">需人工</div>
          <div class="metric-value num danger">{{ showStats ? stats.manual : "--" }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">已完成</div>
          <div class="metric-value num done">{{ showStats ? stats.completed : "--" }}</div>
        </div>
        <div class="metric" title="已取消或未知状态">
          <div class="metric-label">其他</div>
          <div class="metric-value num">{{ showStats ? stats.other : "--" }}</div>
        </div>
      </div>

      <n-card size="small" class="list-card">
        <div class="filters">
          <n-select
            v-model:value="filterStatus"
            :options="STATUS_OPTIONS"
            placeholder="全部状态"
            clearable
            style="width: 168px"
            data-testid="rolls-status-filter"
          />
          <span class="filter-note num">共 {{ filteredCount }} 条</span>
        </div>

        <div v-if="readOnly" class="empty-block" data-testid="rolls-owner-empty">
          <n-empty description="查看他人账号时暂不展示换月计划，请返回我的账号" />
        </div>
        <div v-else-if="noActiveAccount" class="empty-block" data-testid="no-active-account">
          <n-empty description="未激活交易账号，无法查看或创建换月计划">
            <template #extra>
              <n-button size="small" type="primary" tertiary @click="$router.push('/accounts')">
                前往交易账号页
              </n-button>
            </template>
          </n-empty>
        </div>
        <div v-else-if="rows.length > 0" class="table-wrap">
          <table class="rolls-table">
            <thead>
              <tr>
                <th>账号</th>
                <th>品种</th>
                <th>旧 → 新</th>
                <th>方向</th>
                <th>计划 / 已平 / 已开</th>
                <th>状态</th>
                <th>触发源</th>
                <th>检测时间</th>
                <th>目标执行 bar</th>
                <th>失败原因</th>
                <th class="actions">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in rows"
                :key="row.plan_id"
                data-testid="rolls-row"
                :data-plan-id="row.plan_id"
                class="roll-row"
                @click="openDetail(row)"
              >
                <td class="dim">{{ accountName(row.account_id) }}</td>
                <td class="symbol">{{ row.symbol }}</td>
                <td class="num">{{ row.old_contract }} → {{ row.new_contract }}</td>
                <td>
                  <span :class="row.direction === 'LONG' ? 'up' : 'down'">
                    {{ directionLabel(row.direction) }}
                  </span>
                </td>
                <td class="num">
                  {{ fmt(row.planned_qty, 0) }} / {{ fmt(row.close_filled, 0) }} /
                  {{ fmt(row.open_filled, 0) }}
                  <span v-if="Number(row.reduced_qty) > 0" class="dim">
                    缩量 {{ fmt(row.reduced_qty, 0) }}
                  </span>
                </td>
                <td>
                  <n-tag size="small" :bordered="false" :type="statusType(row.status)">
                    {{ statusLabel(row.status) }}
                  </n-tag>
                </td>
                <td class="dim">{{ triggerLabel(row.trigger_source) }}</td>
                <td class="dim num">{{ formatTime(row.detected_at) }}</td>
                <td class="dim num">{{ formatTime(row.target_exec_bar_ts) }}</td>
                <td class="error-cell" :title="row.last_error ?? undefined">
                  {{ lastErrorText(row) }}
                </td>
                <td class="actions" @click.stop>
                  <n-space :size="4" justify="end">
                    <n-button
                      size="tiny"
                      data-testid="rolls-detail"
                      @click="openDetail(row)"
                    >
                      详情
                    </n-button>
                    <n-button
                      v-if="canRetry(row)"
                      size="tiny"
                      data-testid="rolls-retry-action"
                      @click="openAction('retry', row)"
                    >
                      重试
                    </n-button>
                    <n-button
                      v-if="canResolve(row)"
                      size="tiny"
                      type="warning"
                      tertiary
                      data-testid="rolls-resolve-action"
                      @click="openAction('resolve', row)"
                    >
                      人工解决
                    </n-button>
                    <n-button
                      v-if="canCancel(row)"
                      size="tiny"
                      type="error"
                      tertiary
                      data-testid="rolls-cancel-action"
                      @click="openAction('cancel', row)"
                    >
                      取消
                    </n-button>
                  </n-space>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <!-- 三态互斥：请求失败时只给错误/重试，不渲染空态或创建入口。 -->
        <div v-else-if="error" class="empty-block" data-testid="rolls-error-block">
          <n-empty description="换月计划加载失败，请重试">
            <template #extra>
              <n-button size="small" @click="refresh()">重试</n-button>
            </template>
          </n-empty>
        </div>
        <div v-else class="empty-block" data-testid="rolls-empty">
          <n-empty description="暂无换月计划">
            <template #extra>
              <n-button size="small" data-testid="rolls-empty-create" @click="openCreate">
                手工预检 / 创建计划
              </n-button>
            </template>
          </n-empty>
        </div>
      </n-card>

      <!-- 详情抽屉：腿 / 成交 / 成本（NOT_APPLICABLE → 不适用）/ 事件 / 风险 -->
      <n-drawer
        v-model:show="showDetail"
        :width="drawerWidth"
        placement="right"
        @after-leave="clearDetail"
      >
        <n-drawer-content :title="detailTitle" closable data-testid="rolls-detail-drawer">
          <n-spin :show="detailLoading">
            <n-alert v-if="detailError" type="error" class="page-alert" data-testid="rolls-detail-error">
              <div class="alert-row">
                <span>{{ errorText(detailError) }}</span>
                <n-button
                  size="tiny"
                  tertiary
                  @click="activePlanId && loadDetail(activePlanId)"
                >
                  重试
                </n-button>
              </div>
            </n-alert>
            <n-empty v-else-if="!detail" description="暂无详情" />
            <div v-else class="detail-body" data-testid="rolls-detail-body">
              <div class="detail-tags">
                <n-tag size="small" :bordered="false" :type="statusType(detail.status)">
                  {{ statusLabel(detail.status) }}
                </n-tag>
                <n-tag size="small" :bordered="false">
                  {{ directionLabel(detail.direction) }}头
                </n-tag>
                <n-tag size="small" :bordered="false">
                  {{ ownershipLabel(detail.ownership_kind) }}
                </n-tag>
                <n-tag size="small" :bordered="false">
                  {{ triggerLabel(detail.trigger_source) }}
                </n-tag>
              </div>

              <!-- 首屏只保留进度/时间/失败原因；成本与持仓构成收进次级折叠区。 -->
              <div class="detail-grid">
                <div><span class="label">账号</span>{{ accountName(detail.account_id) }}</div>
                <div><span class="label">品种</span>{{ detail.symbol }}</div>
                <div class="num"><span class="label">旧 → 新</span>{{ detail.old_contract }} → {{ detail.new_contract }}</div>
                <div class="num"><span class="label">计划 / 已平 / 已开</span>{{ fmt(detail.planned_qty, 0) }} / {{ fmt(detail.close_filled, 0) }} / {{ fmt(detail.open_filled, 0) }}</div>
                <div class="num"><span class="label">事件时间</span>{{ formatTime(detail.event_ts) }}</div>
                <div class="num"><span class="label">检测时间</span>{{ formatTime(detail.detected_at) }}</div>
                <div class="num"><span class="label">目标执行 bar</span>{{ formatTime(detail.target_exec_bar_ts) }}</div>
                <div class="num"><span class="label">开始 / 结束</span>{{ formatTime(detail.started_at) }} / {{ formatTime(detail.finished_at) }}</div>
                <div class="num"><span class="label">尝试次数</span>{{ detail.attempts }}</div>
              </div>

              <n-alert
                v-if="detail.last_error"
                type="warning"
                :bordered="false"
                class="page-alert"
                data-testid="rolls-detail-last-error"
              >
                失败/人工原因：{{ lastErrorText(detail) }}
              </n-alert>

              <div v-if="detail.reduced_qty && Number(detail.reduced_qty) > 0" class="section-hint" data-testid="rolls-reduced-hint">
                超过策略单品种上限：旧仓全平，新仓按上限缩量（ROLL_REDUCED_BY_POSITION_LIMIT）。
              </div>

              <details class="secondary-group" data-testid="rolls-detail-secondary">
                <summary data-testid="rolls-detail-secondary-toggle">成本口径与持仓构成</summary>
                <div class="detail-grid secondary">
                  <div class="num"><span class="label">策略 / 手工 / 系统外</span>{{ fmt(detail.strategy_qty, 0) }} / {{ fmt(detail.manual_qty, 0) }} / {{ fmt(detail.external_qty, 0) }}</div>
                  <div class="num"><span class="label">无均价仓 / 缩量</span>{{ fmt(detail.cost_unknown_qty, 0) }} / {{ fmt(detail.reduced_qty, 0) }}</div>
                  <div class="num"><span class="label">成本口径</span>{{ costSourceText(detail.cost_basis_source) }}</div>
                  <div class="num"><span class="label">成本基准价</span>{{ costPriceText(detail.cost_basis_price) }}</div>
                  <div class="num"><span class="label">计划 ID</span>{{ detail.plan_id }}</div>
                </div>
              </details>

              <h3 class="section-title">腿</h3>
              <div v-if="detailLegs.length === 0" class="section-hint">该计划没有生成腿（预检阻断转发人工）。</div>
              <div v-else class="table-wrap">
                <table class="rolls-table compact">
                  <thead>
                    <tr>
                      <th>组</th>
                      <th>腿</th>
                      <th>合约</th>
                      <th>方向</th>
                      <th>数量 / 成交</th>
                      <th>状态</th>
                      <th>保护单</th>
                      <th>成本口径 / 价</th>
                      <th>错误</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="leg in detailLegs" :key="`${leg.leg_group}-${leg.leg_type}-${leg.seq}`">
                      <td class="dim">{{ legGroupLabel(leg.leg_group) }}</td>
                      <td>{{ legTypeLabel(leg.leg_type) }}</td>
                      <td class="num">{{ leg.contract }}</td>
                      <td>{{ directionLabel(leg.direction) }}</td>
                      <td class="num">{{ fmt(leg.quantity, 0) }} / {{ fmt(leg.filled_qty, 0) }}</td>
                      <td>
                        <n-tag size="tiny" :bordered="false" :type="legStatusType(leg.status)">
                          {{ legStatusLabel(leg.status) }}
                        </n-tag>
                      </td>
                      <td class="dim num">{{ leg.protective_id ?? "—" }}</td>
                      <td class="num">
                        {{ costSourceText(leg.cost_basis_source) }} /
                        {{ costPriceText(leg.cost_basis_price) }}
                      </td>
                      <td class="error-cell" :title="leg.error ?? undefined">
                        {{ leg.error ? reasonText(leg.error) : "—" }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <h3 class="section-title">风险事件</h3>
              <div v-if="detailRisks.length === 0" class="section-hint">无风险事件。</div>
              <ul v-else class="event-list">
                <li v-for="(risk, index) in detailRisks" :key="`risk-${index}`">
                  <n-tag size="tiny" :bordered="false" :type="risk.severity === 'CRITICAL' ? 'error' : risk.severity === 'HIGH' ? 'warning' : 'default'">
                    {{ risk.severity }}
                  </n-tag>
                  <span class="event-name">{{ riskRuleText(risk.rule) }}</span>
                  <span v-if="detailSummary(risk.detail)" class="event-detail">
                    {{ reasonText(detailSummary(risk.detail) as string) }}
                  </span>
                  <span class="dim num">{{ formatTime(risk.created_at) }}</span>
                </li>
              </ul>

              <h3 class="section-title">审计事件</h3>
              <div v-if="detailEvents.length === 0" class="section-hint">暂无审计事件。</div>
              <ul v-else class="event-list">
                <li v-for="(event, index) in detailEvents" :key="`event-${index}`">
                  <span class="event-name">{{ auditActionText(event.action) }}</span>
                  <span class="dim">{{ event.actor ?? "系统" }}</span>
                  <span v-if="detailSummary(event.detail)" class="event-detail">
                    {{ reasonText(detailSummary(event.detail) as string) }}
                  </span>
                  <span class="dim num">{{ formatTime(event.created_at) }}</span>
                </li>
              </ul>

              <div class="detail-actions">
                <n-button
                  v-if="canRetry(detail)"
                  size="small"
                  data-testid="rolls-detail-retry"
                  @click="openAction('retry', detail)"
                >
                  重试
                </n-button>
                <n-button
                  v-if="canResolve(detail)"
                  size="small"
                  type="warning"
                  tertiary
                  data-testid="rolls-detail-resolve"
                  @click="openAction('resolve', detail)"
                >
                  人工解决
                </n-button>
                <n-button
                  v-if="canCancel(detail)"
                  size="small"
                  type="error"
                  tertiary
                  data-testid="rolls-detail-cancel"
                  @click="openAction('cancel', detail)"
                >
                  取消计划
                </n-button>
              </div>
            </div>
          </n-spin>
        </n-drawer-content>
      </n-drawer>

      <!-- 操作弹窗：失败错误留在弹窗内（F-30） -->
      <n-modal
        v-model:show="showAction"
        preset="card"
        :title="actionMeta.title"
        :closable="!actionSubmitting"
        :mask-closable="!actionSubmitting"
        :close-on-esc="!actionSubmitting"
        :style="{ width: '460px', maxWidth: '94vw' }"
      >
        <n-form label-placement="top" size="small">
          <n-form-item label="计划">
            <span class="readonly-value num" data-testid="rolls-action-target">
              {{ actionTarget?.symbol }} · {{ actionTarget?.old_contract }} →
              {{ actionTarget?.new_contract }} · {{ actionTarget ? statusLabel(actionTarget.status) : "" }}
            </span>
          </n-form-item>
          <n-form-item
            :label="actionReasonRequired ? '处理原因（必填）' : '原因（可选）'"
            :required="actionReasonRequired"
          >
            <n-input
              v-model:value="actionReason"
              type="textarea"
              :rows="3"
              maxlength="500"
              show-count
              placeholder="写入审计；不修改成交与成交价"
              data-testid="rolls-action-reason"
            />
          </n-form-item>
          <div class="form-hint">{{ actionMeta.hint }}</div>
          <n-alert v-if="actionError" type="error" class="modal-alert" data-testid="rolls-action-error">
            {{ actionError }}
          </n-alert>
        </n-form>
        <template #footer>
          <n-space justify="end">
            <n-button :disabled="actionSubmitting" @click="showAction = false">取消</n-button>
            <n-button
              type="primary"
              :loading="actionSubmitting"
              data-testid="rolls-action-submit"
              @click="submitAction"
            >
              {{ actionMeta.positive }}
            </n-button>
          </n-space>
        </template>
      </n-modal>

      <!-- 手工预检/创建：默认 dry_run；真实创建需二次确认 -->
      <n-modal
        v-model:show="showCreate"
        preset="card"
        title="手工预检 / 创建换月计划"
        :closable="!formSubmitting"
        :mask-closable="!formSubmitting"
        :close-on-esc="!formSubmitting"
        :style="{ width: '560px', maxWidth: '94vw' }"
      >
        <n-form label-placement="top" size="small">
          <n-form-item label="交易账号">
            <span class="readonly-value">{{ formAccountName }}</span>
          </n-form-item>
          <n-form-item label="品种" required>
            <n-input
              v-model:value="formSymbol"
              placeholder="如 rb"
              maxlength="32"
              data-testid="rolls-form-symbol"
            />
          </n-form-item>
          <n-form-item label="旧合约" required>
            <n-input
              v-model:value="formOld"
              placeholder="如 rb2701"
              maxlength="32"
              data-testid="rolls-form-old"
            />
          </n-form-item>
          <n-form-item label="新合约" required>
            <n-input
              v-model:value="formNew"
              placeholder="如 rb2705"
              maxlength="32"
              data-testid="rolls-form-new"
            />
          </n-form-item>
          <n-form-item>
            <n-checkbox v-model:checked="dryRun" data-testid="rolls-form-dry-run">
              仅预检（dry_run）· 不创建计划
            </n-checkbox>
          </n-form-item>
          <div class="form-hint">
            预检只读取持仓/事件并返回计划数量与阻断原因，无副作用。
            真实创建<strong>只生成计划（WAITING_EXEC_BAR）</strong>，不在收盘后下单；
            实际移仓由执行器在下一个目标执行 bar 完成。
          </div>
          <n-alert v-if="formError" type="error" class="modal-alert" data-testid="rolls-form-error">
            {{ formError }}
          </n-alert>
          <n-alert
            v-if="blockedReasons.length > 0"
            type="warning"
            :bordered="false"
            class="modal-alert"
            data-testid="rolls-blocked-reasons"
          >
            <div class="blocked-title">预检阻断原因</div>
            <ul class="reason-list">
              <li v-for="reason in blockedReasons" :key="reason">{{ reason }}</li>
            </ul>
          </n-alert>
        </n-form>

        <div v-if="preview" class="preview-box" data-testid="rolls-preview-result">
          <div class="preview-head">
            <n-tag
              v-if="preview.executable && !preview.manual_required"
              size="small"
              type="success"
              :bordered="false"
            >
              预检通过
            </n-tag>
            <n-tag v-else-if="preview.manual_required" size="small" type="warning" :bordered="false">
              需人工确认
            </n-tag>
            <n-tag v-else size="small" type="warning" :bordered="false">预检不可执行</n-tag>
            <span class="dim num">
              计划 {{ fmt(preview.planned_qty, 0) }} 手 ·
              {{ directionLabel(preview.direction) }}头 ·
              {{ preview.executable ? "可执行" : "不可执行" }}
              <template v-if="preview.deferred"> · 延后</template>
            </span>
          </div>
          <div class="preview-meta num">
            策略 {{ fmt(preview.strategy_qty, 0) }} / 手工 {{ fmt(preview.manual_qty, 0) }} /
            系统外 {{ fmt(preview.external_qty, 0) }} · 无均价 {{ fmt(preview.cost_unknown_qty, 0) }} ·
            缩量 {{ fmt(preview.reduced_qty, 0) }} · 成本口径 {{ costSourceText(preview.cost_basis_source) }}
          </div>
          <div
            v-if="!preview.executable && preview.reasons.length === 0"
            class="form-hint"
            data-testid="rolls-preview-next-step"
          >
            当前不可直接执行：请检查该账号的持仓、主力合约与柜台对账状态后重新预检；
            仍不可执行请联系管理员确认换月事件与行情。
          </div>
          <ul v-if="preview.reasons.length > 0" class="reason-list">
            <li v-for="reason in preview.reasons" :key="reason">{{ reasonText(reason) }}</li>
          </ul>
          <div class="table-wrap">
            <table class="rolls-table compact">
              <thead>
                <tr>
                  <th>组</th>
                  <th>腿</th>
                  <th>合约</th>
                  <th>方向</th>
                  <th>数量</th>
                  <th>成本口径 / 价</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="leg in preview.legs" :key="`${leg.leg_group}-${leg.leg_type}-${leg.seq}`">
                  <td class="dim">{{ legGroupLabel(leg.leg_group) }}</td>
                  <td>{{ legTypeLabel(leg.leg_type) }}</td>
                  <td class="num">{{ leg.contract }}</td>
                  <td>{{ directionLabel(leg.direction) }}</td>
                  <td class="num">{{ fmt(leg.quantity, 0) }}</td>
                  <td class="num">
                    {{ costSourceText(leg.cost_basis_source) }} /
                    {{ costPriceText(leg.cost_basis_price) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div v-if="createResult" class="preview-box" data-testid="rolls-create-result">
          <div class="preview-head">
            <n-tag size="small" type="warning" :bordered="false">
              {{ createResult.reused ? "已复用现有计划" : "已创建计划" }}
            </n-tag>
            <span class="dim num">{{ statusLabel(createResult.status) }}</span>
          </div>
          <div class="form-hint">
            当前仅生成计划，未下单；执行器将在目标执行 bar 平旧、开新并迁移保护单。
          </div>
          <ul v-if="createResult.reasons.length > 0" class="reason-list">
            <li v-for="reason in createResult.reasons" :key="reason">{{ reasonText(reason) }}</li>
          </ul>
        </div>

        <template #footer>
          <n-space justify="end">
            <n-button :disabled="formSubmitting" @click="showCreate = false">关闭</n-button>
            <n-button
              :loading="formSubmitting"
              data-testid="rolls-form-preview"
              @click="submitPreview"
            >
              预检
            </n-button>
            <n-button
              type="primary"
              :disabled="dryRun || formSubmitting"
              :title="dryRun ? '请先关闭“仅预检”再真实创建' : '二次确认后创建计划（不下单）'"
              data-testid="rolls-form-create"
              @click="requestCreate"
            >
              真实创建计划
            </n-button>
          </n-space>
        </template>
      </n-modal>

      <OrderConfirmModal
        v-model:show="showCreateConfirm"
        title="确认创建换月计划"
        :summary="`${formAccountName} · ${formSymbol.trim()}：${formOld.trim()} → ${formNew.trim()}。仅生成计划（WAITING_EXEC_BAR），不在收盘后下单，执行由目标 bar 完成。`"
        :submitting="formSubmitting"
        positive-text="确认创建"
        test-id="rolls-create-confirm"
        @confirm="confirmCreate"
        @cancel="cancelCreate"
      />
    </div>
  </n-spin>
</template>

<style scoped>
.rolls-page { padding: 4px 0 24px; }
.page-head { display: flex; align-items: flex-end; justify-content: space-between; margin-bottom: 12px; }
.page-title { font-size: var(--page-title-size); font-weight: 600; }
.page-sub { margin-top: 4px; font-size: 12px; color: var(--text-tertiary); }
.page-alert { margin-bottom: var(--page-gap); }
.alert-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.updated-at { font-size: 11px; color: var(--text-tertiary); }
.readonly-value { font-size: 13px; color: var(--text-primary); }
.metrics { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; margin-bottom: 12px; }
.metric { padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-surface); }
.metric-label { font-size: 11px; color: var(--text-tertiary); }
.metric-value { margin-top: 4px; font-size: 18px; font-weight: 600; }
.metric-value.warn { color: var(--warn); }
/* 状态语义与涨跌色分离：需人工用告警红，完成用中性色，不用 .up/.down。 */
.metric-value.danger { color: var(--error); }
.metric-value.done { color: var(--text-primary); }
.list-card { min-height: 400px; }
.filters { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.filter-note { margin-left: auto; color: var(--text-tertiary); font-size: 12px; }
.table-wrap { overflow-x: auto; }
.rolls-table { width: 100%; border-collapse: collapse; font-size: 12px; min-width: 1080px; }
.rolls-table.compact { min-width: 720px; }
.rolls-table th, .rolls-table td { padding: 10px 8px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }
.rolls-table th { color: var(--text-secondary); font-weight: 500; font-size: 11px; white-space: nowrap; }
.rolls-table tbody tr:hover { background: var(--bg-hover); }
.rolls-table .actions { text-align: right; white-space: nowrap; }
/* ≤1100（角色卡断点）：表格横滚时操作列固定在右侧（对齐 UsersView 做法）。 */
@media (max-width: 1100px) {
  .rolls-table:not(.compact) th.actions,
  .rolls-table:not(.compact) td:last-child {
    position: sticky;
    right: 0;
    z-index: 1;
    background: var(--bg-surface);
    box-shadow: inset 1px 0 0 var(--border);
  }
  .roll-row:hover td:last-child { background: var(--bg-hover); }
}
.roll-row { cursor: pointer; }
.symbol { font-weight: 600; }
.dim { color: var(--text-tertiary); font-size: 11px; margin-top: 2px; }
.up { color: var(--up); }
.down { color: var(--down); }
.error-cell { color: var(--error, #e5484d); font-size: 11px; max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.empty-block { display: flex; align-items: center; justify-content: center; min-height: 380px; padding: 24px 0; }
.form-hint { margin-top: 4px; color: var(--text-tertiary); font-size: 11px; line-height: 1.6; }
.modal-alert { margin-top: var(--page-gap); }
.blocked-title { font-weight: 500; margin-bottom: 4px; }
.reason-list { margin: 4px 0 0; padding-left: 18px; font-size: 12px; line-height: 1.7; }
.detail-body { padding-bottom: 12px; }
.detail-tags { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 12px; }
.detail-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 16px; font-size: 12px; }
.detail-grid .label { display: inline-block; min-width: 104px; color: var(--text-tertiary); }
.secondary-group { margin: 14px 0 4px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-hover); }
.secondary-group > summary { cursor: pointer; padding: 8px 12px; font-size: 12px; color: var(--text-secondary); }
.secondary-group .detail-grid { padding: 0 12px 10px; }
.section-title { margin: 18px 0 8px; font-size: 13px; font-weight: 600; }
.section-hint { color: var(--text-tertiary); font-size: 12px; line-height: 1.7; }
.event-list { list-style: none; margin: 0; padding: 0; }
.event-list li { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 6px 0; border-bottom: 1px solid var(--border); font-size: 12px; }
.event-name { font-weight: 500; }
.event-detail { color: var(--text-secondary); }
.detail-actions { display: flex; gap: 8px; justify-content: flex-end; margin-top: 18px; }
.preview-box { margin-top: var(--page-gap); padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-hover); }
.preview-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.preview-meta { margin-top: 6px; font-size: 12px; color: var(--text-secondary); }
@media (max-width: 1100px) {
  .metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .page-head { align-items: flex-start; gap: 8px; flex-direction: column; }
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .detail-grid { grid-template-columns: 1fr; }
}
</style>
