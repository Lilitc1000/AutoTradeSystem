/** 回测自动跟踪逐日名单加载（GET /api/backtest/runs/{run_id}/universe）。
 *
 *  只读 artifact：404（未记录）/422（不适用）映射为“不适用（历史任务未记录）”；
 *  网络/服务错误保留可重试错误；切换任务时用请求序号丢弃旧响应。
 */

import { ref } from "vue";
import { BacktestApiError, backtestApi } from "../../../api/backtest";
import { normalizeBacktestUniverse, type BacktestUniverseTimeline } from "../../../lib/backtestUniverse";
import { errorText } from "../../../lib/errors";
import type { RollingUniversePolicy } from "../../../lib/rollingUniverse";

export function useBacktestUniverse() {
  const timeline = ref<BacktestUniverseTimeline | null>(null);
  const loading = ref(false);
  const error = ref<string | null>(null);
  const notApplicable = ref(false);
  let _seq = 0;

  function reset(): void {
    _seq += 1;
    timeline.value = null;
    loading.value = false;
    error.value = null;
    notApplicable.value = false;
  }

  async function load(runId: string, options: { fallbackPolicy?: RollingUniversePolicy | null } = {}): Promise<void> {
    const seq = ++_seq;
    loading.value = true;
    error.value = null;
    notApplicable.value = false;
    try {
      const raw = await backtestApi.universe(runId);
      if (seq !== _seq) return;
      const normalized = normalizeBacktestUniverse(raw, { runId, fallbackPolicy: options.fallbackPolicy ?? null });
      if (!normalized.ready) {
        timeline.value = null;
        notApplicable.value = true;
        return;
      }
      timeline.value = normalized;
      notApplicable.value = false;
    } catch (e) {
      if (seq !== _seq) return;
      const status = e instanceof BacktestApiError ? e.status : null;
      if (status === 404 || status === 422) {
        timeline.value = null;
        notApplicable.value = true;
        error.value = null;
        return;
      }
      timeline.value = null;
      notApplicable.value = false;
      error.value = errorText(e, "跟踪名单加载失败");
    } finally {
      if (seq === _seq) loading.value = false;
    }
  }

  return { timeline, loading, error, notApplicable, load, reset };
}
