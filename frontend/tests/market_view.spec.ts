/** MarketView 列表态：加载失败可重试、无品种与搜索无结果文案区分（F80 P1）。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import MarketView from "../src/views/MarketView.vue";
import { useMarketStore } from "../src/stores/market";
import type { InstrumentItem } from "../src/api/market";

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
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
