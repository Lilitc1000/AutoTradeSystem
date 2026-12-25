/** 策略实例：新建实例表单/订阅草稿、单实例启停、批量启动与运行日志。
 *
 *  停止确认由页面注入（统一内容型确认弹窗在 versionActions），本 composable
 *  只发启动请求与日志请求；`requestStopInstance` 由父层注入避免环依赖。
 */

import { computed, reactive, ref, type ComputedRef, type Ref } from "vue";
import type { MessageApi } from "naive-ui";
import { ApiAbortError } from "../../../api/client";
import {
  strategiesApi,
  type InstanceUniverseResponse,
  type StrategyDetail,
  type StrategyInstance,
  type StrategyLogItem,
  type StrategyVersion,
} from "../../../api/strategies";
import { errorText } from "../../../lib/errors";
import { buildInstanceUniverseView, modalCurrentMembersText, policyForVersion, type InstanceUniverseView } from "../../../lib/instanceUniverse";
import { autoPolicyOfPlan, type RollingUniversePolicy } from "../../../lib/rollingUniverse";
import { isDryRunFailure, operationErrorMessage } from "../../../lib/strategy_dry_run";
import { isActiveInstanceStatus } from "../../../lib/strategy_display";
import { TIMEFRAME_LABEL } from "../../../lib/strategy_ir";
import {
  instanceIntervalsOf,
  instancePlanOf,
  instanceSymbolsOf,
  prefillSubscriptionRows,
  validateSubscriptionRows,
  type StrategyBusyState,
  type StrategyEditorTab,
  type SubscriptionDraft,
} from "../lib/detail_form";

export interface StrategyInstancesOptions {
  detail: Ref<StrategyDetail | null>;
  versions: ComputedRef<StrategyVersion[]>;
  selected: ComputedRef<StrategyVersion | null>;
  currentVersion: ComputedRef<number | null>;
  strategyInstances: ComputedRef<StrategyInstance[]>;
  legacy: ComputedRef<boolean>;
  busy: Ref<StrategyBusyState>;
  actionError: Ref<string | null>;
  editorTab: Ref<StrategyEditorTab>;
  hasActiveAccount: ComputedRef<boolean>;
  isAdmin: ComputedRef<boolean>;
  message: MessageApi;
  refreshInstances: () => Promise<void>;
  refreshDetailOnly: () => Promise<void>;
  requestStopInstance: (inst: StrategyInstance) => void;
  /** 已有自动跟踪实例的名单状态；用于弹窗“当前生效名单”摘要（取不到时显示启动说明）。 */
  instanceUniverses?: Ref<Record<string, InstanceUniverseResponse>>;
  dryRun: {
    invalidateDryRun: () => void;
    showMutationDryRunFailure: (error: unknown) => void;
    clearDryRunResult: () => void;
  };
}

export function useStrategyInstances(options: StrategyInstancesOptions) {
  const busyInstance = ref<string | null>(null);

  const instanceOpen = ref(false);
  const instanceForm = reactive({
    version: 1,
    capital: "1000000",
  });
  const instanceSubscriptions = ref<SubscriptionDraft[]>([]);
  const instanceError = ref<string | null>(null);
  const instanceBusy = ref(false);

  const versionOptions = computed(() =>
    options.versions.value.map((item) => ({
      label: `v${item.version}${item.changelog ? ` · ${item.changelog}` : ""}`,
      value: item.version,
    })),
  );
  /** 实例所选版本的 PLAN（旧版本缺少版本快照时回退详情顶层）。 */
  const instanceVersion = computed(() => options.versions.value.find((item) => item.version === instanceForm.version) ?? options.selected.value);
  const instancePlan = computed(() => instancePlanOf(options.detail.value, instanceVersion.value, options.currentVersion.value));
  const instanceSymbols = computed(() => instanceSymbolsOf(instancePlan.value, options.detail.value));
  const instanceSymbolOptions = computed(() => instanceSymbols.value.map((symbol) => ({ label: symbol, value: symbol })));
  const instanceIntervals = computed(() => instanceIntervalsOf(instancePlan.value));
  const instanceIntervalOptions = computed(() =>
    instanceIntervals.value.map((value) => ({
      label: TIMEFRAME_LABEL[value as keyof typeof TIMEFRAME_LABEL] ?? value,
      value,
    })),
  );
  /** 选中版本的自动跟踪条件；手动版本为 null。 */
  const instanceAutoPolicy = computed<RollingUniversePolicy | null>(() => autoPolicyOfPlan(instancePlan.value) ?? policyForVersion(instanceVersion.value));
  const instanceAutoMode = computed(() => instanceAutoPolicy.value !== null || instanceVersion.value?.universe_mode === "auto_turnover");
  const instanceCycleText = computed(() => {
    const plan = instancePlan.value;
    const evaluation = plan?.timeframes?.evaluation?.length ? plan.timeframes.evaluation : instanceIntervals.value;
    const execution = plan?.timeframes?.execution || instanceIntervals.value[instanceIntervals.value.length - 1] || "";
    const evalText = evaluation.length ? `评估 ${evaluation.join(" / ")}` : "评估未记录";
    const execText = execution ? `执行 ${execution}` : "执行未记录";
    return `${evalText} · ${execText}`;
  });
  const instanceCurrentMembersText = computed(() => {
    const policy = instanceAutoPolicy.value;
    if (!policy) return "";
    const views: Record<string, InstanceUniverseView> = {};
    for (const [instanceId, raw] of Object.entries(options.instanceUniverses?.value ?? {})) {
      views[instanceId] = buildInstanceUniverseView(raw, policy);
    }
    return modalCurrentMembersText(options.strategyInstances.value, views, policy);
  });

  function prefillSubscriptions() {
    instanceSubscriptions.value = prefillSubscriptionRows(instanceSymbols.value, instanceIntervals.value);
  }

  function addSubscription() {
    instanceSubscriptions.value = [
      ...instanceSubscriptions.value,
      {
        symbol: instanceSymbols.value[0] ?? "rb",
        interval: instanceIntervals.value[0] ?? "15m",
      },
    ];
  }

  function removeSubscription(index: number) {
    if (instanceSubscriptions.value.length <= 1) return;
    instanceSubscriptions.value = instanceSubscriptions.value.filter((_, idx) => idx !== index);
  }

  function updateSubscription(index: number, patch: Partial<SubscriptionDraft>) {
    instanceSubscriptions.value = instanceSubscriptions.value.map((row, idx) => (idx === index ? { ...row, ...patch } : row));
  }

  function onInstanceVersionChange(value: string | number | null) {
    if (typeof value !== "number") return;
    instanceForm.version = value;
    instanceError.value = null;
    prefillSubscriptions();
  }

  function openInstance() {
    if (!options.detail.value) return;
    if (options.legacy.value) {
      options.message.warning("历史策略需迁移后运行，不能创建实例");
      return;
    }
    // C12/§8.1.7：新建实例默认绑定 current_version；用户仍可在弹窗内改选其他版本。
    instanceForm.version = options.currentVersion.value ?? options.versions.value[options.versions.value.length - 1]?.version ?? 1;
    instanceForm.capital = "1000000";
    prefillSubscriptions();
    instanceError.value = null;
    instanceOpen.value = true;
  }

  function onInstanceModalClosed() {
    instanceError.value = null;
  }

  async function submitInstance() {
    if (!options.detail.value || instanceBusy.value) return;
    instanceError.value = null;
    const auto = instanceAutoMode.value;
    const subError = auto ? null : validateSubscriptionRows(instanceSubscriptions.value);
    if (subError) {
      instanceError.value = subError;
      return;
    }
    instanceBusy.value = true;
    try {
      const capital = Number(instanceForm.capital);
      if (!Number.isFinite(capital) || capital <= 0) throw new Error("资金切片必须为正数");
      const base = { version: instanceForm.version, capital_slice: String(capital) };
      // 自动跟踪实例订阅由生效名单派生：不提交/不携带手动订阅集合；手动版本保持原载荷。
      const payload = auto
        ? base
        : {
            ...base,
            subscriptions: instanceSubscriptions.value.map((row) => ({
              symbol: row.symbol,
              interval: row.interval,
            })),
          };
      await strategiesApi.createInstance(options.detail.value.strategy_id, payload);
      instanceOpen.value = false;
      options.editorTab.value = "monitor";
      options.message.success("实例已创建，当前为已停止状态；启动后绑定当前激活交易账号");
      await Promise.all([options.refreshInstances(), options.refreshDetailOnly()]);
    } catch (e) {
      instanceError.value = errorText(e);
    } finally {
      instanceBusy.value = false;
    }
  }

  async function startStrategyAll() {
    if (!options.detail.value || options.busy.value) return;
    if (options.legacy.value) {
      options.message.warning("历史策略需迁移后运行，不能启动");
      return;
    }
    if (!options.hasActiveAccount.value && !options.isAdmin.value) {
      options.message.warning("请先创建并激活交易账号");
      return;
    }
    options.actionError.value = null;
    options.busy.value = "start";
    try {
      const result = await strategiesApi.startStrategy(options.detail.value.strategy_id);
      const failed = result.failed ?? [];
      if (failed.length) {
        options.actionError.value = `部分实例操作失败：${failed.map((item) => `${item.instance_id}（${item.message || item.code}）`).join("；")}`;
      } else {
        options.message.success("已提交启动全部实例");
        options.dryRun.clearDryRunResult();
      }
      await Promise.all([options.refreshInstances(), options.refreshDetailOnly()]);
    } catch (e) {
      // 启动门禁失败（dry-run fail-closed）由运行检查卡单独展示，避免操作卡重复同一条错误。
      if (isDryRunFailure(e)) {
        options.dryRun.showMutationDryRunFailure(e);
      } else {
        options.actionError.value = operationErrorMessage(e, "启动失败，请稍后重试。");
      }
    } finally {
      options.busy.value = "";
    }
  }

  /** 启动立即执行；停止统一走确认弹窗（不自动平仓）。 */
  function requestToggleInstance(inst: StrategyInstance) {
    if (isActiveInstanceStatus(inst.status)) {
      options.requestStopInstance(inst);
      return;
    }
    void startInstance(inst);
  }

  async function startInstance(inst: StrategyInstance) {
    if (options.legacy.value) {
      options.message.warning("历史策略需迁移后运行，不能启动");
      return;
    }
    if (busyInstance.value) {
      // F-24：按钮已禁用；若从其他入口触发，给出明确提示而不是静默 return。
      if (busyInstance.value !== inst.instance_id) {
        options.message.warning("正在处理其他实例，请稍候");
      }
      return;
    }
    if (!options.hasActiveAccount.value && !options.isAdmin.value) {
      options.message.warning("请先创建并激活交易账号");
      return;
    }
    busyInstance.value = inst.instance_id;
    options.actionError.value = null;
    try {
      await strategiesApi.start(inst.instance_id);
      options.message.success("实例已提交启动，绑定当前激活交易账号");
      options.dryRun.clearDryRunResult();
      await Promise.all([options.refreshInstances(), options.refreshDetailOnly()]);
    } catch (e) {
      // 启动门禁失败（dry-run fail-closed）由运行检查卡单独展示，避免操作卡重复同一条错误。
      if (isDryRunFailure(e)) {
        options.dryRun.showMutationDryRunFailure(e);
      } else {
        options.actionError.value = operationErrorMessage(e, "启动失败，请稍后重试。");
      }
    } finally {
      busyInstance.value = null;
    }
  }

  /* ---------------- 日志 ---------------- */

  const logsOpen = ref(false);
  const logsInstance = ref<StrategyInstance | null>(null);
  const logs = ref<StrategyLogItem[]>([]);
  const logsLoading = ref(false);
  const logsError = ref<string | null>(null);
  /** 日志请求可取消（U-07）：关闭弹窗/重试/组件卸载时放弃在途请求。 */
  let _logsController: AbortController | null = null;

  function _cancelLogs() {
    _logsController?.abort();
    _logsController = null;
  }

  async function loadLogs(inst: StrategyInstance) {
    _cancelLogs();
    const controller = new AbortController();
    _logsController = controller;
    logsLoading.value = true;
    logsError.value = null;
    try {
      logs.value = (await strategiesApi.logs(inst.instance_id, 200, controller.signal)).logs;
    } catch (e) {
      if (e instanceof ApiAbortError) return;
      logs.value = [];
      logsError.value = errorText(e);
    } finally {
      if (_logsController === controller) {
        _logsController = null;
        logsLoading.value = false;
      }
    }
  }

  /** U-07：取消在途日志加载；只读请求，不影响策略实例运行。 */
  function cancelLogs() {
    _cancelLogs();
    logsLoading.value = false;
  }

  async function openLogs(inst: StrategyInstance) {
    logsInstance.value = inst;
    logsOpen.value = true;
    logs.value = [];
    logsError.value = null;
    await loadLogs(inst);
  }

  function retryLogs() {
    if (logsInstance.value) void loadLogs(logsInstance.value);
  }

  function onLogsModalClosed() {
    // 关闭弹窗即放弃在途日志请求，避免离开后继续等待长请求。
    cancelLogs();
    logsError.value = null;
  }

  return {
    busyInstance,
    instanceOpen,
    instanceForm,
    instanceSubscriptions,
    instanceError,
    instanceBusy,
    instanceAutoMode,
    instanceAutoPolicy,
    instanceCycleText,
    instanceCurrentMembersText,
    versionOptions,
    instanceVersion,
    instancePlan,
    instanceSymbols,
    instanceSymbolOptions,
    instanceIntervals,
    instanceIntervalOptions,
    prefillSubscriptions,
    addSubscription,
    removeSubscription,
    updateSubscription,
    onInstanceVersionChange,
    openInstance,
    onInstanceModalClosed,
    submitInstance,
    startStrategyAll,
    requestToggleInstance,
    startInstance,
    logsOpen,
    logsInstance,
    logs,
    logsLoading,
    logsError,
    loadLogs,
    cancelLogs,
    openLogs,
    retryLogs,
    onLogsModalClosed,
  };
}
