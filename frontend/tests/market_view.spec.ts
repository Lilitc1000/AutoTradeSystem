/** MarketView 列表态：加载失败可重试、无品种与搜索无结果文案区分（F80 P1）。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import MarketView from "../src/views/MarketView.vue";
import Sparkline from "../src/components/Sparkline.vue";
import { useMarketStore } from "../src/stores/market";
import type { InstrumentItem, QuoteSnapshot } from "../src/api/market";

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = 0;
  closed = false;
  constructor(public url: string) {
    FakeEventSource.instances.push(this);
  }
  close(): void {
    this.closed = true;
    this.readyState = 2;
  }
}

function liveQuote(overrides: Partial<QuoteSnapshot> = {}): QuoteSnapshot {
  return {
    symbol: "rb",
    ts: new Date().toISOString(),
    last: "3010",
    pre_settlement: "3000",
    change_pct: 0.33,
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    live: true,
    ...overrides,
  };
}

function jsonResponse(data: unknown): Response {
  return { ok: true, json: async () => data } as Response;
}

function instrument(overrides: Partial<InstrumentItem> = {}): InstrumentItem {
  return {
    symbol: "rb",
    name: "螺纹钢",
    exchange: "SHFE",
    multiplier: "10",
    tick_size: "1",
    last_close: 3032,
    prev_close: 3031,
    change_pct: 0.03,
    has_minute: true,
    ...overrides,
  };
}

let instrumentsHandler: () => Promise<Response>;

async function mountView() {
  const pinia = createPinia();
  setActivePinia(pinia);
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/market/instruments")) return instrumentsHandler();
      if (url.includes("/api/market/quotes")) return jsonResponse({ quotes: {} });
      return jsonResponse({});
    }),
  );
  const wrapper = mount(
    {
      components: { MarketView, NMessageProvider },
      template: `<n-message-provider><MarketView /></n-message-provider>`,
    },
    { global: { plugins: [pinia] } },
  );
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  instrumentsHandler = async () => jsonResponse({ instruments: [] });
  FakeEventSource.instances = [];
  // 手工 mount 的用例也要有 EventSource（列表页会建批量 tick 订阅）。
  vi.stubGlobal("EventSource", FakeEventSource);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("MarketView 列表状态", () => {
  it("品种加载失败：显示区域错误 + 重试；重试成功后不再显示错误", async () => {
    instrumentsHandler = async () =>
      ({ ok: false, status: 500, text: async () => "boom" }) as Response;
    const wrapper = await mountView();

    expect(wrapper.get('[data-testid="market-error"]').text()).toContain("品种列表加载失败");
    expect(wrapper.find('[data-testid="market-no-match"]').exists()).toBe(false);

    instrumentsHandler = async () => jsonResponse({ instruments: [] });
    await wrapper.get('[data-testid="market-retry"]').trigger("click");
    await flushPromises();

    expect(wrapper.find('[data-testid="market-error"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="market-empty"]').text()).toContain("暂无可交易品种");
  });

  it("无品种与搜索无结果使用不同文案", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const market = useMarketStore();
    market.instruments = [instrument()];
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });

    const wrapper = mount(
      {
        components: { MarketView, NMessageProvider },
        template: `<n-message-provider><MarketView /></n-message-provider>`,
      },
      { global: { plugins: [pinia] } },
    );
    await flushPromises();

    // 有品种：不显示空态
    expect(wrapper.find('[data-testid="market-empty"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="market-no-match"]').exists()).toBe(false);

    await wrapper.get("input").setValue("zzz");
    expect(wrapper.get('[data-testid="market-no-match"]').text()).toContain("未找到匹配品种");
    expect(wrapper.find('[data-testid="market-empty"]').exists()).toBe(false);
  });

  it("搜索计数随筛选联动，空态可一键清除搜索（U-10）", async () => {
    const list = [
      instrument({ symbol: "rb", name: "螺纹钢" }),
      instrument({ symbol: "hc", name: "热卷" }),
    ];
    instrumentsHandler = async () => jsonResponse({ instruments: list });
    const wrapper = await mountView();

    const count = () => wrapper.get('[data-testid="market-count"]').text();
    expect(count()).toContain("共 2 个品种");
    expect(wrapper.findAll(".market-card")).toHaveLength(2);

    await wrapper.get("input").setValue("rb");
    expect(count()).toContain("匹配 1 / 共 2 个品种");
    expect(wrapper.findAll(".market-card")).toHaveLength(1);

    await wrapper.get("input").setValue("zzz");
    expect(count()).toContain("匹配 0 / 共 2 个品种");
    const empty = wrapper.get('[data-testid="market-no-match"]');
    expect(empty.text()).toContain("未找到匹配品种");
    expect(empty.text()).toContain("试试品种代码");

    await wrapper.get('[data-testid="market-clear-search"]').trigger("click");
    expect(count()).toContain("共 2 个品种");
    expect(wrapper.findAll(".market-card")).toHaveLength(2);
    expect(wrapper.find('[data-testid="market-no-match"]').exists()).toBe(false);
  });

  it("无品种（无错误）显示暂无可交易品种，不显示搜索无结果", async () => {
    const wrapper = await mountView();

    const empty = wrapper.get('[data-testid="market-empty"]');
    expect(empty.text()).toContain("暂无可交易品种");
    expect(empty.text()).toContain("请确认行情服务已启动");
    expect(wrapper.find('[data-testid="market-empty-retry"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="market-no-match"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="market-error"]').exists()).toBe(false);
  });
});

describe("MarketView 实时走势", () => {
  it("sparkline 使用实时 tickSeries 追加更新，颜色跟随实时涨跌", async () => {
    const item = instrument({
      today_closes: [3000, 3002],
      today_ts: ["2026-11-13T09:00:00", "2026-11-13T09:05:00"],
    });
    instrumentsHandler = async () => jsonResponse({ instruments: [item] });
    const wrapper = await mountView();
    const market = useMarketStore();

    market.quotes = { rb: liveQuote() };
    await nextTick();
    const spark = wrapper.findComponent(Sparkline);
    expect(spark.props("values")).toEqual([3000, 3002]);
    expect(spark.props("up")).toBe(true);

    // 实时 tick 到达：历史末尾之后追加，不再只读静态 today_closes
    market.tickSeries = {
      rb: [{ ts: Date.parse("2026-11-13T09:06:00"), price: 2990, avg: null }],
    };
    await nextTick();
    expect(spark.props("values")).toEqual([3000, 3002, 2990]);
    // 颜色仍按实时涨跌幅（正）着色，不按走势最后一点方向
    expect(spark.props("up")).toBe(true);
  });

  it("列表页卸载时关闭批量 tick 订阅并清空列表 tickSeries（切页不残留 SSE/内存）", async () => {
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });
    const wrapper = await mountView();
    expect(FakeEventSource.instances.length).toBeGreaterThan(0);
    const market = useMarketStore();
    market.tickSeries = {
      rb: [{ ts: Date.parse("2026-11-13T09:06:00"), price: 2990, avg: null }],
      other: [{ ts: Date.parse("2026-11-13T09:06:00"), price: 1, avg: null }],
    };

    wrapper.unmount();

    expect(FakeEventSource.instances.every((source) => source.closed)).toBe(true);
    // MarketView 订阅的品种被释放；非本页品种不受影响。
    expect(market.tickSeries.rb).toBeUndefined();
    expect(market.tickSeries.other).toHaveLength(1);
  });
});
