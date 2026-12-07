/** 该策略的历史回测列表（详情页「回测」tab）。 */

import { ref, type Ref } from "vue";
import { backtestApi, type BacktestRunSummary } from "../../../api/backtest";
import type { StrategyDetail } from "../../../api/strategies";
import { errorText } from "../../../lib/errors";

export interface StrategyBacktestRunsOptions {
  detail: Ref<StrategyDetail | null>;
  navigateToBacktest: (runId: string) => void;
}

export function useStrategyBacktestRuns(options: StrategyBacktestRunsOptions) {
  const backtestRuns = ref<BacktestRunSummary[]>([]);
  const backtestLoading = ref(false);
  const backtestError = ref<string | null>(null);
  let _backtestSeq = 0;

  async function loadBacktestRuns() {
    if (!options.detail.value) return;
    const seq = ++_backtestSeq;
    backtestLoading.value = true;
    backtestError.value = null;
    try {
      const resp = await backtestApi.runs({ limit: 200 });
      if (seq !== _backtestSeq) return;
      backtestRuns.value = resp.runs.filter(
        (run) => run.strategy_id === options.detail.value?.strategy_id,
      );
    } catch (e) {
      if (seq !== _backtestSeq) return;
      backtestRuns.value = [];
      backtestError.value = errorText(e, "该策略回测记录加载失败");
    } finally {
      if (seq === _backtestSeq) backtestLoading.value = false;
    }
  }

  function onEditorTab(value: string | number) {
    if (String(value) === "backtest") void loadBacktestRuns();
  }

  function openBacktest(runId: string) {
    options.navigateToBacktest(runId);
  }

  return {
    backtestRuns,
    backtestLoading,
    backtestError,
    loadBacktestRuns,
    onEditorTab,
    openBacktest,
  };
}
