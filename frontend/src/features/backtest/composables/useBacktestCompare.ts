/** 回测对比选择/报告加载（F5-B3，从 BacktestView 抽出；设计 §3.2 useBacktestCompare）。 */

import { ref, type Ref } from "vue";
import { useMessage } from "naive-ui";
import { backtestApi, type BacktestReport, type BacktestRunSummary } from "../../../api/backtest";
import { errorText } from "../../../lib/errors";

export function useBacktestCompare(runs: Ref<BacktestRunSummary[]>) {
  const message = useMessage();
  const compareIds = ref<string[]>([]);
  const compareOpen = ref(false);
  const compareLoading = ref(false);
  const compareError = ref<string | null>(null);
  const compareReports = ref<{ run: BacktestRunSummary; report: BacktestReport | null }[]>([]);

  function toggleCompare(runId: string, checked: boolean) {
    if (checked) {
      if (compareIds.value.length >= 3) {
        message.warning("最多同时对比 3 个任务");
        return;
      }
      compareIds.value = [...compareIds.value, runId];
    } else {
      compareIds.value = compareIds.value.filter((id) => id !== runId);
    }
  }

  async function openCompare() {
    if (compareIds.value.length < 2) {
      message.warning("至少选择 2 个任务");
      return;
    }
    compareOpen.value = true;
    compareLoading.value = true;
    compareError.value = null;
    try {
      const rows: { run: BacktestRunSummary; report: BacktestReport | null }[] = [];
      const results = await Promise.allSettled(
        compareIds.value.map(async (runId) => {
          const summary = runs.value.find((item) => item.run_id === runId);
          if (!summary) return null;
          const resp = await backtestApi.report(runId);
          return { run: summary, report: resp.report };
        }),
      );
      for (const result of results) {
        if (result.status === "fulfilled" && result.value) rows.push(result.value);
      }
      compareReports.value = rows;
      if (rows.length < 2) compareError.value = "部分任务报告不可用，已跳过";
    } catch (e) {
      compareError.value = errorText(e, "对比加载失败");
    } finally {
      compareLoading.value = false;
    }
  }

  return {
    compareIds,
    compareOpen,
    compareLoading,
    compareError,
    compareReports,
    toggleCompare,
    openCompare,
  };
}
