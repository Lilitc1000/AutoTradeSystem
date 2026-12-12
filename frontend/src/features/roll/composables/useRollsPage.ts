/** 换月计划页面的状态与动作编排（列表 / 详情抽屉 / 重试 / 人工解决 / 取消 / 预检创建）。
 *
 *  职责：账号上下文、筛选、15s 静默轮询、详情抽屉、操作弹窗与手工预检/创建全部在此；
 *  页面壳只保留布局与文案。
 *
 *  边界：
 *  - 页面只读当前激活账号的计划；查看他人 owner 时按现有只读约定不提供读写；
 *  - 409 预检阻断：主文案走 errorText，阻断原因从 context.reasons 翻译成中文；
 *  - 写操作后刷新列表与详情（状态机可能已被执行器推进）；失败提示留在弹窗内。
 */

import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { useMessage } from "naive-ui";
import {
  auditActionText,
  blockedReasonList,
  parseRollErrorDetail,
  reasonText,
  riskRuleText,
  rollsApi,
  type RollCreateResult,
  type RollPlanView,
  type RollPreviewView,
} from "../../../api/rolls";
import { useTradeAccountsStore } from "../../../stores/tradeAccounts";
import { useOwnerScopeStore } from "../../../stores/ownerScope";
import { errorText } from "../../../lib/errors";
import { fmt } from "../../../lib/format";
import {
  CANCELLABLE_STATUSES,
  STATUS_OPTIONS,
  costPriceText,
  costSourceText,
  detailSummary,
  directionLabel,
  formatTime,
  lastErrorText,
  legGroupLabel,
  legStatusLabel,
  legStatusType,
  legTypeLabel,
  ownershipLabel,
  rollStats,
  statusLabel,
  statusType,
  triggerLabel,
} from "../lib/roll_display";

type ActionKind = "retry" | "resolve" | "cancel";

export function useRollsPage() {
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

  const filteredCount = computed(() => rows.value.length);
  /** 只读 owner/无激活账号时统计不显示 0（0 会被误读为「没有计划」）。 */
  const showStats = computed(() => !readOnly.value && activeId.value !== null);
  const stats = computed(() => rollStats(rows.value));

  function accountName(accountId: number): string {
    return accounts.accounts.find((item) => item.id === accountId)?.name ?? `#${accountId}`;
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

  return {
    accountName,
    actionError,
    actionMeta,
    actionReason,
    actionReasonRequired,
    actionSubmitting,
    actionTarget,
    activeId,
    activePlanId,
    auditActionText,
    blockedReasons,
    canCancel,
    cancelCreate,
    canResolve,
    canRetry,
    clearDetail,
    confirmCreate,
    costPriceText,
    costSourceText,
    createResult,
    detail,
    detailError,
    detailEvents,
    detailLegs,
    detailLoading,
    detailRisks,
    detailSummary,
    detailTitle,
    directionLabel,
    drawerWidth,
    dryRun,
    error,
    errorText,
    filteredCount,
    filterStatus,
    fmt,
    formAccountName,
    formatTime,
    formError,
    formNew,
    formOld,
    formSubmitting,
    formSymbol,
    lastErrorText,
    lastUpdatedAt,
    legGroupLabel,
    legStatusLabel,
    legStatusType,
    legTypeLabel,
    loadDetail,
    loading,
    noActiveAccount,
    openAction,
    openCreate,
    openDetail,
    ownerScope,
    ownershipLabel,
    preview,
    readOnly,
    reasonText,
    refresh,
    requestCreate,
    riskRuleText,
    rows,
    showAction,
    showCreate,
    showCreateConfirm,
    showDetail,
    showStats,
    stats,
    STATUS_OPTIONS,
    statusLabel,
    statusType,
    submitAction,
    submitPreview,
    triggerLabel,

  };
}
