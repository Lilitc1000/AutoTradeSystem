/** 回测列表/详情路由与成交定位（S-09 增量回归）。
 *
 *  覆盖：
 *  - `/backtest` 只显示列表，点击任务 push `/backtest/:runId` 详情，返回列表；
 *  - 列表/详情/成交时间显示完整日期时间（YYYY-MM-DD HH:mm:ss）；
 *  - 点击成交行切到 K 线 Tab，按成交 symbol 加载 bars，并把视窗定位到
 *    不晚于成交时间的那根 bar；
 *  - 成交早于 K 线范围时定位最近的首根并给出提示（不吸附标记冒充）。
 *
 *  KLineChart 用轻量 stub 替换（jsdom 无 canvas；图表绘制由 E2E 覆盖）。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter, type Router } from "vue-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BacktestReport, BacktestRunSummary, BacktestTrade } from "../src/api/backtest";
import { useAuthStore } from "../src/stores/auth";
import BacktestView from "../src/features/backtest/BacktestView.vue";
import { jsonResponse } from "./helpers/http";

vi.mock("../src/components/KLineChart.vue", () => ({
  default: {
    name: "KLineChartStub",
    props: {
      bars: { type: Array, default: () => [] },
      symbol: { type: String, default: "" },
      interval: { type: String, default: "" },
      markers: { type: Array, default: () => [] },
      focusTs: { type: [String, Number], default: null },
      initialOverlay: { type: Array, default: () => [] },
    },
    template: '<div data-testid="kline-stub" />',
  },
}));

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

const RUN: BacktestRunSummary = {
  run_id: "run-1",
  owner_id: 1,
  strategy_id: "TREND_ATR",
  strategy_name: null,
  param_version: 3,
  universe: ["rb", "cu", "i", "m", "au", "ag", "al", "zn"],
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

const TRADE: BacktestTrade = {
  symbol: "rb",
  contract: "rb2701",
  direction: "LONG",
  offset: "OPEN",
  quantity: "1",
  price: "3000",
  commission: "1.2",
  pnl: null,
  ts: "2026-11-13T10:30:00",
};

const REPORT: BacktestReport = {
  run_id: RUN.run_id,
  config: { strategy_type: "TREND_ATR" },
  metrics: { total_return_pct: "1.2" },
  signal_stats: {},
};

const BARS = [
  {
    ts: "2026-11-13T09:00:00",
    open: 2980,
    high: 3000,
    low: 2970,
    close: 2990,
    volume: 10,
    open_interest: 1,
  },
  {
    ts: "2026-11-13T10:00:00",
    open: 2990,
    high: 3010,
    low: 2980,
    close: 3000,
    volume: 12,
    open_interest: 1,
  },
  {
    ts: "2026-11-13T11:00:00",
    open: 3000,
    high: 3020,
    low: 2990,
    close: 3010,
    volume: 8,
    open_interest: 1,
  },
];
const EARLY_BARS = [
  {
    ts: "2026-10-01T09:00:00",
    open: 2800,
    high: 2820,
    low: 2790,
    close: 2810,
    volume: 10,
    open_interest: 1,
  },
  {
    ts: "2026-10-01T10:00:00",
    open: 2810,
    high: 2830,
    low: 2805,
    close: 2825,
    volume: 12,
    open_interest: 1,
  },
];

let wrappers: ReturnType<typeof mount>[] = [];

function installFetch(trade: BacktestTrade) {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/users")) return Promise.resolve(jsonResponse({ users: [] }));
      if (url.includes("/reports/")) {
        return Promise.resolve(
          jsonResponse({
            run_id: RUN.run_id,
            status: "SUCCEEDED",
            error: null,
            report: REPORT,
            trades: [trade],
          }),
        );
      }
      if (url.includes("/trades")) {
        return Promise.resolve(jsonResponse({ run_id: RUN.run_id, total: 1, trades: [trade] }));
      }
      if (url.includes("/equity")) {
        return Promise.resolve(jsonResponse({ run_id: RUN.run_id, points: [] }));
      }
      if (url.includes("/api/market/bars")) {
        const bars = trade.ts.startsWith("2026-10") ? EARLY_BARS : BARS;
        return Promise.resolve(jsonResponse({ symbol: "rb", interval: "day", bars, source: "test" }));
      }
      if (url.includes("/api/backtest/runs/")) return Promise.resolve(jsonResponse(RUN));
      if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse({ runs: [RUN] }));
      return Promise.resolve(jsonResponse({}));
    }),
  );
}

async function mountAt(path: string, trade: BacktestTrade = TRADE) {
  const pinia = createPinia();
  setActivePinia(pinia);
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role: "admin" };

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  installFetch(trade);

  const router: Router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/backtest", name: "backtest", component: BacktestView },
      { path: "/backtest/:runId", name: "backtest-detail", component: BacktestView, props: true },
    ],
  });
  await router.push(path);
  await router.isReady();

  const wrapper = mount(
    {
      components: { NMessageProvider },
      template: `<n-message-provider><router-view /></n-message-provider>`,
    },
    { global: { plugins: [pinia, router] } },
  );
  wrappers.push(wrapper);
  await flushPromises();
  await flushPromises();
  return { wrapper, router };
}

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("回测列表 / 详情独立路由", () => {
  it("列表页无详情；点击任务 push 详情；返回按钮回到列表", async () => {
    const { wrapper, router } = await mountAt("/backtest");

    expect(router.currentRoute.value.path).toBe("/backtest");
    expect(wrapper.find('[data-testid="backtest-detail-card"]').exists()).toBe(false);
    // 列表时间显示完整年份
    expect(wrapper.get('[data-testid="backtest-run-row"]').text()).toContain("2026-11-13 02:00:00");

    await wrapper.get('[data-testid="backtest-run-row"]').trigger("click");
    await flushPromises();
    await flushPromises();

    expect(router.currentRoute.value.path).toBe("/backtest/run-1");
    const detail = wrapper.get('[data-testid="backtest-detail-card"]');
    expect(detail.text()).toContain(RUN.run_id);

    await wrapper.get('[data-testid="backtest-back"]').trigger("click");
    await flushPromises();

    expect(router.currentRoute.value.path).toBe("/backtest");
    expect(wrapper.find('[data-testid="backtest-detail-card"]').exists()).toBe(false);
  });

  it("直接打开详情 URL 加载任务；头部按钮区与长 universe 分离", async () => {
    const { wrapper } = await mountAt("/backtest/run-1");

    const head = wrapper.get(".detail-head");
    const meta = head.get(".strategy-meta");
    expect(meta.get(".meta-universe").attributes("title")).toContain("rb, cu, i, m, au, ag, al, zn");
    expect(head.find(".detail-actions").exists()).toBe(true);
    // 按钮不随 universe 文本伸缩（CSS flex:0 0 auto）
    expect(head.findAll(".detail-actions button").length).toBeGreaterThan(0);
  });

  it("R-11.3/11.5：列表与详情显示实际区间；摘要条 5 项主指标，原 6 指标卡保留", async () => {
    const { wrapper } = await mountAt("/backtest");
    expect(wrapper.get('[data-testid="backtest-run-range"]').text()).toContain("2026-11-09 ~ 2026-11-13");

    const { wrapper: detail } = await mountAt("/backtest/run-1");
    const summary = detail.get('[data-testid="backtest-summary"]');
    expect(summary.findAll(".summary-item")).toHaveLength(5);
    expect(summary.get('[data-testid="backtest-summary-range"]').text()).toContain("区间 2026-11-09 ~ 2026-11-13");
    // 历史报告（REPORT.config 无 roll_* 字段）按新语义兜底为「不适用」，原因在 note 说明一次，
    // 不再以 0 冒充缺失的换月次数。
    expect(summary.get('[data-testid="backtest-summary-rolls"]').text()).toContain("换月 不适用");
    // 压缩摘要不替换既有指标卡（E2E 对 .metric 数量有断言）。
    expect(detail.findAll(".metrics .metric")).toHaveLength(6);
    // 最大回撤是风险幅度而非方向涨跌：摘要卡与指标卡都不得借用跌绿。
    expect(summary.findAll(".summary-item")[1].get(".summary-value").classes()).not.toContain("text-down");
    expect(detail.findAll(".metrics .metric")[1].get(".metric-value").classes()).not.toContain("text-down");
  });
});

describe("成交行点击定位 K 线", () => {
  it("成交时间完整显示；点击成交行切 K 线 Tab、按品种加载并定位到不晚于成交的 bar", async () => {
    const { wrapper } = await mountAt("/backtest/run-1");

    const row = wrapper.get('[data-testid="backtest-trade-row"]');
    expect(row.text()).toContain("2026-11-13 10:30:00");

    await row.trigger("click");
    await flushPromises();
    await flushPromises();

    const chart = wrapper.getComponent({ name: "KLineChartStub" });
    expect(chart.props("symbol")).toBe("rb");
    expect(chart.props("focusTs")).toBe("2026-11-13T10:00:00");
    expect(chart.props("markers")).toHaveLength(1);
    expect(chart.props("markers")[0]).toMatchObject({ label: "买", ts: "2026-11-13T10:00:00" });
    expect(wrapper.find('[data-testid="backtest-trade-range-note"]').exists()).toBe(false);
  });

  it("11 月前成交按 before 加载附近 bars，正常定位并画买卖点", async () => {
    const early: BacktestTrade = { ...TRADE, ts: "2026-10-01T09:00:00" };
    const { wrapper } = await mountAt("/backtest/run-1", early);

    await wrapper.get('[data-testid="backtest-trade-row"]').trigger("click");
    await flushPromises();
    await flushPromises();

    const chart = wrapper.getComponent({ name: "KLineChartStub" });
    expect(chart.props("focusTs")).toBe("2026-10-01T09:00:00");
    expect(chart.props("markers")).toHaveLength(1);
    expect(wrapper.find('[data-testid="backtest-trade-range-note"]').exists()).toBe(false);
  });
});
