/** 新建策略向导的自动跟踪草稿与参考名单预览编排。
 *
 *  职责：维护自动跟踪条件字段、与服务端字段错误合并、按请求序号/取消刷新参考名单，
 *  并计算“条件已修改/过期”等派生状态；与手动 universeKeys 互不清空，切回手动恢复原草稿。
 *
 *  约束：
 *  - 自动条件与预览只存在当前页面内存，不写 localStorage；
 *  - 预览请求带 AbortController + 序号：旧响应不得覆盖新条件结果；
 *  - 自动字段默认值/校验文案与后端契约一致；金额按“亿元”文本转整数元；
 *  - 预览不可用不阻塞创建（由向导提交按钮/校验决定），不得把旧数据标成最新。
 */

import { computed, onBeforeUnmount, reactive, ref } from "vue";
import { ApiAbortError } from "../../../api/client";
import { StrategyApiError, strategiesApi } from "../../../api/strategies";
import {
  buildRollingPolicyFromFields,
  defaultRollingUniverseFields,
  isPreviewExpired,
  localDateKey,
  type RollingPreviewError,
  type RollingPreviewResponse,
  type RollingUniverseDraftFields,
  type RollingUniverseFieldErrors,
  type RollingUniversePolicy,
  type UniverseSource,
} from "../../../lib/rollingUniverse";

const SERVER_ERROR_TEXT: Record<keyof RollingUniverseFieldErrors, string> = {
  eligibilityGroups: "所选准入分组不受支持，请重新选择。",
  windowTradingDays: "统计窗口超出支持范围，请调整为 1–250 个交易日。",
  minTurnoverYi: "日均成交额门槛超出支持范围，请调整后重试。",
};

export interface UseRollingUniverseDraftOptions {
  /** 可注入时钟（测试跨日过期状态）；缺省使用系统本地时间。 */
  now?: () => Date;
}

export function useRollingUniverseDraft(options: UseRollingUniverseDraftOptions = {}) {
  const now = options.now ?? (() => new Date());
  const source = ref<UniverseSource>("manual");
  const fields = reactive<RollingUniverseDraftFields>(defaultRollingUniverseFields());
  const serverFieldErrors = ref<Partial<Record<keyof RollingUniverseFieldErrors, string>>>({});
  const todayKey = ref(localDateKey(now()));

  const built = computed(() => buildRollingPolicyFromFields({ ...fields, eligibilityGroups: [...fields.eligibilityGroups] }));
  const policy = computed<RollingUniversePolicy | null>(() => built.value.policy);
  const clientErrors = computed<RollingUniverseFieldErrors>(() => built.value.errors);
  const errors = computed<RollingUniverseFieldErrors>(() => ({
    eligibilityGroups: clientErrors.value.eligibilityGroups ?? serverFieldErrors.value.eligibilityGroups ?? null,
    windowTradingDays: clientErrors.value.windowTradingDays ?? serverFieldErrors.value.windowTradingDays ?? null,
    minTurnoverYi: clientErrors.value.minTurnoverYi ?? serverFieldErrors.value.minTurnoverYi ?? null,
  }));
  const hasFieldErrors = computed(() => Boolean(errors.value.eligibilityGroups || errors.value.windowTradingDays || errors.value.minTurnoverYi));
  /** 没有客户端/服务端字段错误时的可提交条件。 */
  const validPolicy = computed<RollingUniversePolicy | null>(() => (hasFieldErrors.value ? null : policy.value));

  /* ---------------- 参考名单预览 ---------------- */
  const preview = ref<RollingPreviewResponse | null>(null);
  const previewLoading = ref(false);
  const previewError = ref<RollingPreviewError | null>(null);
  const previewPolicyKey = ref<string | null>(null);
  const previewFetchedOn = ref<string | null>(null);
  const currentPolicyKey = computed(() => (policy.value ? JSON.stringify(policy.value) : null));
  const previewDirty = computed(() => preview.value !== null && currentPolicyKey.value !== previewPolicyKey.value);
  const previewExpired = computed(() => isPreviewExpired(preview.value, previewFetchedOn.value, todayKey.value));

  let _previewSeq = 0;
  let _previewController: AbortController | null = null;

  function _cancelPreviewRequest(): void {
    _previewController?.abort();
    _previewController = null;
    _previewSeq += 1;
    previewLoading.value = false;
  }

  function _previewErrorFrom(error: unknown): RollingPreviewError {
    if (error instanceof StrategyApiError) {
      if (error.code === "UNIVERSE_DATA_NOT_READY") return { kind: "not_ready", message: error.message };
      return { kind: "unavailable", message: error.message };
    }
    return { kind: "unavailable", message: error instanceof Error ? error.message : null };
  }

  /** 刷新参考名单：成功才替换；字段级错误映射回对应字段；不可用保留旧结果并标错。 */
  async function refreshPreview(): Promise<void> {
    const target = policy.value;
    if (!target) return;
    _previewController?.abort();
    const controller = new AbortController();
    _previewController = controller;
    const seq = ++_previewSeq;
    previewLoading.value = true;
    previewError.value = null;
    const requestKey = JSON.stringify(target);
    try {
      const response = await strategiesApi.universePreview(target, { signal: controller.signal });
      if (seq !== _previewSeq) return;
      const responsePolicy = response.policy ?? target;
      const normalized: RollingPreviewResponse = { ...response, policy: responsePolicy };
      preview.value = normalized;
      previewPolicyKey.value = requestKey;
      previewFetchedOn.value = localDateKey(now());
      todayKey.value = previewFetchedOn.value;
      previewError.value = null;
    } catch (e) {
      if (seq !== _previewSeq) return;
      if (e instanceof ApiAbortError || (e instanceof Error && e.name === "AbortError")) return;
      previewError.value = _previewErrorFrom(e);
    } finally {
      if (seq === _previewSeq) {
        if (_previewController === controller) _previewController = null;
        previewLoading.value = false;
      }
    }
  }

  /** 切换品种来源：首次进入自动模式按当前条件加载；不清空任何一侧草稿。 */
  function setSource(next: UniverseSource): void {
    source.value = next;
    if (next === "auto") {
      todayKey.value = localDateKey(now());
      if (!preview.value && !previewLoading.value && !previewError.value) void refreshPreview();
    }
  }

  /** 手动清除预览（测试/重开弹窗用）；不触发请求。 */
  function resetPreview(): void {
    _cancelPreviewRequest();
    preview.value = null;
    previewError.value = null;
    previewPolicyKey.value = null;
    previewFetchedOn.value = null;
  }

  /* ---------------- 字段更新与服务端错误 ---------------- */
  function _clearServerError(field: keyof RollingUniverseFieldErrors): void {
    if (serverFieldErrors.value[field]) {
      const next = { ...serverFieldErrors.value };
      delete next[field];
      serverFieldErrors.value = next;
    }
  }

  function setEligibilityGroups(groups: string[]): void {
    fields.eligibilityGroups = [...groups];
    _clearServerError("eligibilityGroups");
  }

  function setWindowTradingDays(value: string): void {
    fields.windowTradingDays = value;
    _clearServerError("windowTradingDays");
  }

  function setMinTurnoverYi(value: string): void {
    fields.minTurnoverYi = value;
    _clearServerError("minTurnoverYi");
  }

  /** 把后端字段错误映射回自动条件字段；返回字段名（未映射返回 null，交向导兜底）。 */
  function applyServerError(error: unknown): keyof RollingUniverseFieldErrors | null {
    if (!(error instanceof StrategyApiError)) return null;
    const pointer = (error.path ?? "").toLowerCase();
    const code = error.code ?? "";
    let field: keyof RollingUniverseFieldErrors | null = null;
    if (code === "UNIVERSE_GROUP_UNSUPPORTED" || pointer.includes("eligibility_groups")) field = "eligibilityGroups";
    else if (code === "UNIVERSE_WINDOW_INVALID" || pointer.includes("window_trading_days")) field = "windowTradingDays";
    else if (code === "UNIVERSE_THRESHOLD_INVALID" || pointer.includes("min_avg_turnover_yuan")) field = "minTurnoverYi";
    if (!field) return null;
    serverFieldErrors.value = { ...serverFieldErrors.value, [field]: SERVER_ERROR_TEXT[field] };
    return field;
  }

  /** 自动条件字段问题（步骤 1 使用）：只暴露已映射的错误，供向导汇总阻断/定位。 */
  const issues = computed<{ field: "eligibility_groups" | "window_trading_days" | "min_avg_turnover_yuan"; message: string }[]>(() => {
    const list: { field: "eligibility_groups" | "window_trading_days" | "min_avg_turnover_yuan"; message: string }[] = [];
    if (errors.value.windowTradingDays) list.push({ field: "window_trading_days", message: errors.value.windowTradingDays });
    if (errors.value.minTurnoverYi) list.push({ field: "min_avg_turnover_yuan", message: errors.value.minTurnoverYi });
    if (errors.value.eligibilityGroups) list.push({ field: "eligibility_groups", message: errors.value.eligibilityGroups });
    return list;
  });

  onBeforeUnmount(() => {
    _cancelPreviewRequest();
  });

  return {
    source,
    fields,
    policy,
    validPolicy,
    errors,
    issues,
    hasFieldErrors,
    preview,
    previewLoading,
    previewError,
    previewDirty,
    previewExpired,
    previewFetchedOn,
    refreshPreview,
    setSource,
    setEligibilityGroups,
    setWindowTradingDays,
    setMinTurnoverYi,
    applyServerError,
    resetPreview,
  };
}

export type RollingUniverseDraftApi = ReturnType<typeof useRollingUniverseDraft>;
