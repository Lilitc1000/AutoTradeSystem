/** 回测 K 线买卖点品种过滤（回归）：历史任务 universe 为空时必须回退到当前显示的
 *  symbols[0]（rb），不能用空 chartSymbol 跳过品种过滤，否则 rb/hc 等多品种成交会
 *  全部画到同一张 K 线上。
 *
 *  组件级定向测试：mock 回测/行情接口，KLineChart 用 stub 替换（jsdom 无 canvas），
 *  只断言父组件传给图表的 symbol 与 markers。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { defineComponent } from "vue";
import type { BacktestReport, BacktestRunSummary, BacktestTrade } from "../src/api/backtest";
import { useAuthStore } from "../src/stores/auth";
import BacktestView from "../src/views/BacktestView.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

/** 只保留父组件关心的 props，避免真实 klinecharts 在 jsdom 初始化。 */
const KLineChartStub = defineComponent({
  name: "KLineChart",
  props: ["bars", "symbol", "interval", "markers", "focusTs", "initialOverlay"],
  template: `<div class="kline-stub" />`,
});

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

/** 历史任务：universe 为空（旧数据）；前端应回退到 symbols[0] = rb。 */
const RUN: BacktestRunSummary = {
  run_id: "run-old",
  owner_id: 1,
  strategy_id: "TREND_ATR",
  strategy_name: null,
  param_version: 1,
  universe: [],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-11-10T02:00:00",
  start_date: null,
  end_date: null,
  started_at: "2026-11-10T02:00:00",
  finished_at: "2026-11-10T02:05:00",
};

const TRADES: BacktestTrade[] = [
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price: "3000",
    commission: "1",
    pnl: null,
    ts: "2026-11-10T09:00:00",
  },
  {
    symbol: "hc",
    contract: "hc2701",
    direction: "SHORT",
    offset: "OPEN",
    quantity: "1",
    price: "3300",
    commission: "1",
    pnl: null,
    ts: "2026-11-10T09:05:00",
  },
];

const REPORT: BacktestReport = {
  run_id: "run-old",
  config: { strategy_type: "TREND_ATR" },
  metrics: {},
  signal_stats: {},
};

const BARS = [
  { ts: "2026-11-10T09:00:00", open: 2990, high: 3010, low: 2980, close: 3000, volume: 10, open_interest: null },
  { ts: "2026-11-11T09:00:00", open: 3000, high: 3020, low: 2990, close: 3010, volume: 12, open_interest: null },
];

let wrappers: ReturnType<typeof mount>[] = [];

async function mountView() {
  const pinia = createPinia();
  setActivePinia(pinia);
  const auth = useAuthStore();
  // 普通用户：不触发 admin 用户列表请求。
  auth.user = { id: 1, username: "e2e", role: "user" };

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/backtest/runs/run-old/trades")) {
        return Promise.resolve(jsonResponse({ run_id: "run-old", total: TRADES.length, trades: TRADES }));
      }
      if (url.includes("/api/backtest/reports/run-old")) {
        return Promise.resolve(
          jsonResponse({ run_id: "run-old", status: "SUCCEEDED", error: null, report: REPORT, trades: TRADES }),
        );
      }
      if (url.includes("/api/backtest/runs/run-old/equity")) {
        return Promise.resolve(jsonResponse({ run_id: "run-old", points: [] }));
      }
      if (url.includes("/api/backtest/runs/run-old")) return Promise.resolve(jsonResponse(RUN));
      if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse({ runs: [RUN] }));
      if (url.includes("/api/market/bars")) {
        return Promise.resolve(
          jsonResponse({ symbol: "rb", interval: "day", bars: BARS, source: "tdx" }),
        );
      }
      return Promise.resolve(jsonResponse({}));
    }),
  );

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/backtest", component: { template: "<div />" } }],
  });
  await router.push("/backtest");
  const wrapper = mount(
    {
      components: { BacktestView, NMessageProvider },
      template: `<n-message-provider><BacktestView run-id="run-old" /></n-message-provider>`,
    },
    {
      global: {
        plugins: [pinia, router],
        stubs: { KLineChart: KLineChartStub },
      },
    },
  );
  wrappers.push(wrapper);
  await flushPromises();
  await flushPromises();
  return wrapper;
}

/** 切到 K 线 Tab（n-tab-pane 非活动时不渲染，必须先点击）。 */
async function openChartTab(wrapper: Awaited<ReturnType<typeof mountView>>) {
  const tab = wrapper
    .findAll(".n-tabs-tab")
    .find((item) => item.text().includes("K 线买卖点"));
  expect(tab, "缺少 K 线买卖点 Tab").toBeTruthy();
  await tab!.trigger("click");
  await flushPromises();
}

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("回测 K 线买卖点品种过滤", () => {
  it("历史任务 universe 为空：图表回退 rb，标记只画 rb 成交（不混入 hc）", async () => {
    const wrapper = await mountView();
    await openChartTab(wrapper);

    const chart = wrapper.findComponent(KLineChartStub);
    expect(chart.exists()).toBe(true);
    expect(chart.props("symbol")).toBe("rb");

    const markers = chart.props("markers") as { contract: string; ts: string }[];
    expect(markers.map((marker) => marker.contract)).toEqual(["rb2701"]);
    expect(markers[0].ts).toBe("2026-11-10T09:00:00");
  });

  it("点击 hc 成交行：图表切到 hc，标记只画 hc（不混入 rb）", async () => {
    const wrapper = await mountView();

    // 成交行在默认“交易明细”Tab；点击后组件自动切到 K 线 Tab。
    const hcRow = wrapper
      .findAll('[data-testid="backtest-trade-row"]')
      .find((row) => row.text().includes("hc2701"));
    expect(hcRow, "缺少 hc 成交行").toBeTruthy();
    await hcRow!.trigger("click");
    await flushPromises();
    await flushPromises();

    const chart = wrapper.findComponent(KLineChartStub);
    expect(chart.props("symbol")).toBe("hc");
    const markers = chart.props("markers") as { contract: string }[];
    expect(markers.map((marker) => marker.contract)).toEqual(["hc2701"]);
  });
});
