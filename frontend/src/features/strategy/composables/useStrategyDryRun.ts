/** 运行检查（R-09）状态机：草稿请求、取消、代次与失败明细映射。
 *
 *  - 不自建 busy：由页面注入共享操作锁，避免与保存/启停并行；
 *  - 切换策略/版本、重载编辑器、刷新详情和卸载时调用 `invalidateDryRun`，
 *    迟到响应因代次不匹配被丢弃。
 */

import { computed, ref, type ComputedRef, type Ref } from "vue";
import { ApiAbortError } from "../../../api/client";
import { strategiesApi, type StrategyVersionPayload } from "../../../api/strategies";
import {
  dryRunErrorInfo,
  isDryRunFailure,
  reportFromResponse,
  sampleText,
  verdictLabel,
  verdictTagType,
  type DryRunReport,
} from "../../../lib/strategy_dry_run";
import { buildDryRunDraft, type StrategyBusyState } from "../lib/detail_form";

export interface StrategyDryRunOptions {
  busy: Ref<StrategyBusyState>;
  legacy: ComputedRef<boolean>;
  getPayload: () => StrategyVersionPayload | null;
}

export function useStrategyDryRun(options: StrategyDryRunOptions) {
  const dryRunReport = ref<DryRunReport | null>(null);
  const dryRunErrorText = ref<string | null>(null);
  const dryRunHint = ref<string | null>(null);
  let _dryRunController: AbortController | null = null;
  /** 运行检查请求代次：旧请求迟到时不得写回 report/error/hint/busy。 */
  let _dryRunEpoch = 0;

  function invalidateDryRun() {
    // 递增代次后再 abort：即使底层请求不响应 abort，迟到响应也会因代次不匹配被丢弃。
    _dryRunEpoch += 1;
    _dryRunController?.abort();
    _dryRunController = null;
    if (options.busy.value === "check") options.busy.value = "";
  }

  function clearDryRunResult() {
    dryRunReport.value = null;
    dryRunErrorText.value = null;
    dryRunHint.value = null;
  }

  /** 保存/启动失败时把 dry-run 明细填进运行检查面板，避免只弹一句 API 错误。 */
  function showMutationDryRunFailure(error: unknown): void {
    if (!isDryRunFailure(error)) return;
    // 保存/启动门禁失败的面板优先于任何在途运行检查，避免旧响应覆盖本次错误明细。
    invalidateDryRun();
    const info = dryRunErrorInfo(error);
    dryRunReport.value = info.report;
    dryRunErrorText.value = info.report ? null : info.summary;
    dryRunHint.value = info.hint;
  }

  /** R-09：运行检查用当前编辑内容（草稿），请求中按钮禁用防重复；可取消。 */
  async function runDryCheck() {
    if (options.busy.value || options.legacy.value) return;
    const payload = options.getPayload();
    if (!payload) return;
    const epoch = ++_dryRunEpoch;
    const controller = new AbortController();
    _dryRunController = controller;
    options.busy.value = "check";
    clearDryRunResult();
    try {
      const response = await strategiesApi.dryRun(buildDryRunDraft(payload), {
        signal: controller.signal,
      });
      if (epoch !== _dryRunEpoch) return;
      dryRunReport.value = reportFromResponse(response);
      dryRunHint.value = "运行检查通过；可保存新版本或启动实例。";
    } catch (e) {
      if (epoch !== _dryRunEpoch) return;
      if (e instanceof ApiAbortError) {
        dryRunHint.value = "已取消本次运行检查；未保存或启动任何内容。";
        return;
      }
      const info = dryRunErrorInfo(e);
      dryRunReport.value = info.report;
      dryRunErrorText.value = info.report ? null : info.summary;
      dryRunHint.value = info.hint;
    } finally {
      if (epoch === _dryRunEpoch) {
        if (_dryRunController === controller) _dryRunController = null;
        options.busy.value = "";
      }
    }
  }

  /** U-07：取消在途运行检查；只读操作，不影响策略/实例。 */
  function cancelDryRunCheck() {
    invalidateDryRun();
    dryRunReport.value = null;
    dryRunErrorText.value = null;
    dryRunHint.value = "已取消本次运行检查；未保存或启动任何内容。";
  }

  const dryRunVerdictText = computed(() =>
    dryRunReport.value ? verdictLabel(dryRunReport.value.verdict) : "",
  );
  const dryRunVerdictType = computed(() =>
    dryRunReport.value ? verdictTagType(dryRunReport.value.verdict) : "warning",
  );
  const dryRunSampleText = computed(() => sampleText(dryRunReport.value?.sample ?? null));

  return {
    dryRunReport,
    dryRunErrorText,
    dryRunHint,
    dryRunVerdictText,
    dryRunVerdictType,
    dryRunSampleText,
    runDryCheck,
    cancelDryRunCheck,
    invalidateDryRun,
    showMutationDryRunFailure,
    clearDryRunResult,
  };
}
