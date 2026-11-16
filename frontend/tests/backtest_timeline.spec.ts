/** B8-D 回测状态时间线 tab：旧报告空态、真实条目、点击定位事件。 */

import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import BacktestTimeline from "../src/components/BacktestTimeline.vue";
import type { BacktestReport } from "../src/api/backtest";

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function report(kind: string): BacktestReport {
  return {
    run_id: "run-1",
    config: {
      kind,
      signal_intervals: ["15m"],
      execution_interval: "1m",
      rules: [{ id: "main", name: "主规则" }],
    },
    metrics: {},
    signal_stats: {},
  };
}

let timelineBody: unknown = { run_id: "run-1", source: "parquet", items: [], total: 0, has_more: false };

function fetchStub(): Promise<Response> {
  return Promise.resolve(jsonResponse(timelineBody));
}

let wrappers: ReturnType<typeof mount>[] = [];

function mountTimeline(kind: string) {
  const wrapper = mount(BacktestTimeline, {
    props: { runId: "run-1", report: report(kind), symbols: ["rb"] },
  });
  wrappers.push(wrapper);
  return wrapper;
}

beforeEach(() => {
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("回测状态时间线（B8-D）", () => {
  it("旧报告无时间线显示明确空态", async () => {
    timelineBody = { run_id: "run-1", source: "parquet", items: [], total: 0, has_more: false };
    const wrapper = mountTimeline("LEGACY");
    await flushPromises();
    await flushPromises();
    expect(wrapper.text()).toContain("该报告未包含状态时间线（旧版本任务）");
  });

  it("IR 报告展示事件并通过点击 emit 定位 K 线", async () => {
    timelineBody = {
      run_id: "run-1",
      source: "parquet",
      total: 1,
      has_more: false,
      items: [
        {
          seq: 1,
          event_type: "INTENT_EXECUTED",
          severity: "INFO",
          ts: "2026-11-15T09:16:00+08:00",
          bar_close_ts: "2026-11-15T09:15:00+08:00",
          symbol: "rb",
          rule_id: "main",
          timeframe: "1m",
          payload: { direction: "LONG", quantity: "2" },
          reason: "cross_over",
          machine_state: "stage_2",
          phase: "建仓",
          intent_id: "intent-1",
          intent_status: "EXECUTED",
        },
      ],
    };
    const wrapper = mountTimeline("IR");
    await flushPromises();
    await flushPromises();

    expect(wrapper.text()).toContain("意图成交");
    expect(wrapper.text()).toContain("多 · 2 手");
    expect(wrapper.text()).toContain("信号 bar 11-15 09:15:00 · 事件 11-15 09:16:00");

    await wrapper.find(".timeline-item").trigger("click");
    expect(wrapper.emitted("locate")?.[0]?.[0]).toMatchObject({
      symbol: "rb",
      seq: 1,
    });
  });
});
