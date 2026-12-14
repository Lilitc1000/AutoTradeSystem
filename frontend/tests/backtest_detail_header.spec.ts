/** 回测详情头：换月指标卡文案阈值。
 *
 *  6 字（如「区间内无换月」）在 24px 字号下单行放不下，必须切文本态（14px、可换行），
 *  否则 nowrap 会越过卡片右缘；5 字以内仍保留大号数字强调。
 */

import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import type { BacktestReport, BacktestRunSummary } from "../src/api/backtest";
import BacktestDetailHeader from "../src/features/backtest/components/BacktestDetailHeader.vue";
import { buildSelectedMeta } from "../src/features/backtest/lib/selected_meta";

const HEADER_RUN: BacktestRunSummary = {
  run_id: "run-roll",
  owner_id: 1,
  strategy_id: "strat-1",
  strategy_name: "测试策略",
  param_version: 1,
  universe: ["rb"],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-11-13T02:00:00",
  start_date: "2026-11-09T00:00:00",
  end_date: "2026-11-13T00:00:00",
  started_at: "2026-11-13T02:00:00",
  finished_at: "2026-11-13T02:05:00",
};

function mountHeader(config: Record<string, unknown>) {
  const report: BacktestReport = {
    run_id: HEADER_RUN.run_id,
    config,
    metrics: {},
    signal_stats: {},
  };
  return mount(BacktestDetailHeader, {
    props: {
      run: HEADER_RUN,
      report,
      allTrades: [],
      selectedMeta: buildSelectedMeta(HEADER_RUN, report),
      canScan: false,
      running: false,
    },
  });
}

describe("回测详情头换月指标卡", () => {
  it("6 字文案进入文本态且完整展示", () => {
    const wrapper = mountHeader({
      roll_applicable: true,
      roll_status: "APPLIED",
      roll_reason: "NO_EVENT_IN_RANGE",
      execution_interval: "day",
      signal_intervals: ["day"],
    });
    const value = wrapper.get('[data-testid="backtest-metric-roll-value"]');
    expect(value.text()).toBe("区间内无换月");
    expect(value.text()).toHaveLength(6);
    expect(value.classes()).toContain("metric-value-text");
    wrapper.unmount();
  });

  it("5 字以内数字文案保留大号强调", () => {
    const wrapper = mountHeader({
      roll_applicable: true,
      roll_status: "APPLIED",
      roll_count: 12345,
      execution_interval: "day",
      signal_intervals: ["day"],
    });
    const value = wrapper.get('[data-testid="backtest-metric-roll-value"]');
    expect(value.text()).toBe("12345");
    expect(value.classes()).not.toContain("metric-value-text");
    wrapper.unmount();
  });

  it("多行历史文案同样进入文本态，不截断", () => {
    const wrapper = mountHeader({ roll_count: 3 });
    const value = wrapper.get('[data-testid="backtest-metric-roll-value"]');
    expect(value.text()).toBe("3（历史任务未记录适用性）");
    expect(value.classes()).toContain("metric-value-text");
    wrapper.unmount();
  });
});
