/** R-26 交易工作台（/dashboard 就地升级）：
 *  - 五 Tab 默认持仓；资金摘要来源/新鲜度沿用 F-97/U-01 口径；
 *  - 每个 Tab 独立分页；持仓行点击/详情跳品种；
 *  - 旧 /protective-orders 管理页删除后，保护单入口只在工作台 Tab。
 *
 *  只覆盖渲染层数据衔接；分页/竞态由 usePagedList 与 E2E 覆盖。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NDatePicker } from "naive-ui";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AccountSummary, Position } from "../src/api/types";
import { TradingDeskView } from "../src/features/trading-desk";
import TradesTab from "../src/features/trading-desk/components/TradesTab.vue";
import KLineDrawer from "../src/features/trading-desk/components/KLineDrawer.vue";
import { isSameRange, todayLocalRange, tradeRangeIso } from "../src/lib/trade_range";
import { DEFAULT_INTERVALS } from "../src/lib/intervals";
import { useKlineInterval } from "../src/shared/composables/useKlineInterval";
import { usePagedList } from "../src/shared/composables/usePagedList";
import type { TradeListItem } from "../src/api/trades";
import { jsonResponse } from "./helpers/http";
import { mountWithProviders } from "./helpers/mount";

const pushMock = vi.fn();
vi.mock("vue-router", () => ({
  useRouter: () => ({ push: pushMock }),
}));

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = FakeEventSource.CONNECTING;
  closed = false;
  constructor(public url = "") {}
  close(): void {
    this.closed = true;
  }
}

const ACTIVE_ACCOUNT = {
  id: 1,
  owner_id: 1,
  name: "测试账号",
  broker_id: "9999",
  user_id: "e2e",
  app_id: "simnow_client_test",
  md_front: "tcp://127.0.0.1:1",
  trade_front: "tcp://127.0.0.1:1",
  is_active: true,
  has_auth_code: true,
  last_test_ok: null,
  last_test_at: null,
  last_test_msg: null,
  created_at: "2026-01-01T00:00:00",
};

function summary(overrides: Partial<AccountSummary> = {}): AccountSummary {
  return {
    equity: "100000",
    realized: "0",
    unrealized: "0",
    margin_used: "0",
    available: "100000",
    risk_ratio: "0",
    position_count: 0,
    initial_capital: "100000",
    pnl_date: null,
    estimated: false,
    source: "BROKER",
    ...overrides,
  };
}

function position(overrides: Partial<Position> = {}): Position {
  return {
    id: 1,
    instance_id: "broker",
    contract: "rb2701",
    symbol: "rb",
    direction: "LONG",
    quantity: "3",
    today_quantity: "3",
    yesterday_quantity: "0",
    avg_price: "3050",
    updated_at: "2026-11-13T02:00:00",
    source: "BROKER",
    float_pnl: "120",
    float_pnl_source: "BROKER",
    ...overrides,
  };
}

let summaryPayload: AccountSummary;
let positionsPayload: Position[];
let requests: string[] = [];

async function mountTradingDesk() {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.includes("/api/accounts")) return jsonResponse({ accounts: [ACTIVE_ACCOUNT] });
      if (url.includes("/api/trading/positions")) {
        return jsonResponse({
          positions: positionsPayload,
          total: positionsPayload.length,
          page: 1,
          limit: 20,
          local_positions: [],
          broker_positions: positionsPayload,
          source: "BROKER",
          broker_available: true,
          broker_ok: true,
          broker_checked_at: "2026-11-13T02:00:00",
          account_id: 1,
        });
      }
      if (url.includes("/api/trading/account-summary")) return jsonResponse(summaryPayload);
      if (url.includes("/api/trading/orders")) return jsonResponse({ orders: [], total: 0 });
      if (url.includes("/api/trading/trades")) return jsonResponse({ trades: [], total: 0 });
      if (url.includes("/api/market/instruments")) return jsonResponse({ instruments: [] });
      if (url.includes("/api/protective-orders")) return jsonResponse({ protective_orders: [], total: 0 });
      return jsonResponse({});
    }),
  );

  const wrapper = mountWithProviders(TradingDeskView, {
    user: { id: 1, username: "e2e", role: "user" },
  });
  await flushPromises();
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  requests = [];
  pushMock.mockReset();
  summaryPayload = summary();
  positionsPayload = [];
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("交易工作台 Tab 与默认态", () => {
  it("五个 Tab 按 持仓/挂单/委托/成交/保护单 排列，默认持仓", async () => {
    const wrapper = await mountTradingDesk();
    const tabs = wrapper.findAll('[role="tab"]');
    expect(tabs.map((tab) => tab.text())).toEqual(["持仓", "挂单", "委托", "成交", "保护单"]);
    expect(wrapper.get('[data-testid="desk-tab-positions"]').attributes("aria-selected")).toBe("true");
    expect(wrapper.get('[data-testid="desk-tab-open-orders"]').attributes("aria-selected")).toBe("false");
    wrapper.unmount();
  });

  it("默认持仓分页请求带 page/limit，并显示后端 total", async () => {
    positionsPayload = [position()];
    const wrapper = await mountTradingDesk();
    expect(requests.some((url) => url.includes("/api/trading/positions") && url.includes("page=1") && url.includes("limit=20"))).toBe(true);
    expect(wrapper.get('[data-testid="positions-total"]').text()).toContain("共 1 条");
    expect(wrapper.get('[data-testid="position-contract"]').text()).toBe("rb2701");
    wrapper.unmount();
  });

  it("持仓行与详情按钮跳转品种详情，不提供行内平仓", async () => {
    positionsPayload = [position()];
    const wrapper = await mountTradingDesk();
    expect(wrapper.get('[data-testid="positions-tab"]').text()).not.toContain("平仓");
    await wrapper.get('[data-testid="position-detail-rb2701-LONG"]').trigger("click");
    expect(pushMock).toHaveBeenCalledWith("/market/rb");
    wrapper.unmount();
  });
});

describe("成交时间范围（R-26 时区）", () => {
  it("本地自然日边界序列化为带 Z 的 UTC ISO（CST 为前一天 16:00Z 起）", () => {
    const today = new Date();
    const [startMs, endMs] = todayLocalRange(today);
    const range = tradeRangeIso([startMs, endMs], todayLocalRange(today));
    expect(range).not.toBeNull();
    const { start, end } = range!;
    expect(start).toMatch(/Z$/);
    expect(end).toMatch(/Z$/);

    const desktopStart = new Date(start);
    const desktopEnd = new Date(end);
    expect(desktopStart.getHours()).toBe(0);
    expect(desktopStart.getMinutes()).toBe(0);
    expect(desktopStart.getSeconds()).toBe(0);
    expect(desktopEnd.getHours()).toBe(23);
    expect(desktopEnd.getMinutes()).toBe(59);

    // CST 00:00–08:00 的成交必须落在今日范围内（修复前会漏）。
    const early = new Date(today.getFullYear(), today.getMonth(), today.getDate(), 7, 59, 59, 999).getTime();
    expect(desktopStart.getTime()).toBeLessThanOrEqual(new Date(today.getFullYear(), today.getMonth(), today.getDate(), 0, 0, 0, 0).getTime());
    expect(desktopEnd.getTime()).toBeGreaterThanOrEqual(early);

    if (today.getTimezoneOffset() === -480) {
      expect(start).toBe(new Date(startMs).toISOString());
      expect(start.slice(11, 16)).toBe("16:00");
    }
  });

  it("成交 Tab 默认请求 start/end 带 Z，不再发送无时区裸时间", async () => {
    const wrapper = await mountTradingDesk();
    await wrapper.get('[data-testid="desk-tab-trades"]').trigger("click");
    await flushPromises();
    await flushPromises();

    // account store 的 /trades?account_id 不带分页；工作台请求必须带 start/end。
    const url = requests.find((item) => item.includes("/api/trading/trades") && item.includes("start="));
    expect(url).toBeTruthy();
    const params = new URL(url!, "http://localhost").searchParams;
    const start = params.get("start");
    const end = params.get("end");
    expect(start).toMatch(/Z$/);
    expect(end).toMatch(/Z$/);
    expect(start).not.toMatch(/T00:00:00$/);
    expect(end).not.toMatch(/T23:59:59$/);
    wrapper.unmount();
  });
});

describe("isSameRange（跨午夜/自定义判断）", () => {
  it("同一组本地自然日视为相同，跨午夜视为不同", () => {
    const day1 = new Date(2026, 0, 10, 12, 0, 0);
    const day2 = new Date(2026, 0, 11, 0, 5, 0);
    const range1 = todayLocalRange(day1);
    const range2 = todayLocalRange(day2);
    expect(isSameRange(range1, [...range1])).toBe(true);
    expect(isSameRange(range1, range2)).toBe(false);
    // 顺序无关
    expect(isSameRange([range1[1], range1[0]], range1)).toBe(true);
  });

  it("自定义区间不等于默认今日；null 只与 null 相同", () => {
    const today = todayLocalRange(new Date(2026, 0, 11, 12, 0, 0));
    const custom: [number, number] = [new Date(2026, 0, 5, 0, 0, 0, 0).getTime(), new Date(2026, 0, 6, 23, 59, 59, 999).getTime()];
    expect(isSameRange(custom, today)).toBe(false);
    expect(isSameRange(null, today)).toBe(false);
    expect(isSameRange(null, null)).toBe(true);
  });
});

describe("TradesTab 跨日默认区间（R-26 reviewer）", () => {
  function mountTrades() {
    vi.stubGlobal("ResizeObserver", ResizeObserverStub);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        requests.push(url);
        if (url.includes("/api/trading/trades")) return jsonResponse({ trades: [], total: 0 });
        return jsonResponse({});
      }),
    );
    return mount(TradesTab, {
      props: { accountId: 1, ownerId: null, readOnly: false, active: true, refreshToken: 0 },
      global: { stubs: { TradeDetailModal: true } },
    });
  }

  function lastTradeParams(): URLSearchParams {
    const url = [...requests].reverse().find((item) => item.includes("/api/trading/trades"));
    expect(url).toBeTruthy();
    return new URL(url!, "http://localhost").searchParams;
  }

  afterEach(() => {
    vi.useRealTimers();
  });

  it("进入成交 Tab 时若仍是旧默认区间，跨午夜自动滚到新的今天并 reload", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 0, 10, 12, 0, 0));
    const wrapper = mountTrades();
    await flushPromises();
    expect(lastTradeParams().get("start")).toBe(new Date(2026, 0, 10, 0, 0, 0, 0).toISOString());

    vi.setSystemTime(new Date(2026, 0, 11, 0, 5, 0));
    await wrapper.setProps({ active: false });
    await flushPromises();
    await wrapper.setProps({ active: true });
    await flushPromises();

    const params = lastTradeParams();
    expect(params.get("start")).toBe(new Date(2026, 0, 11, 0, 0, 0, 0).toISOString());
    expect(params.get("end")).toBe(new Date(2026, 0, 11, 23, 59, 59, 999).toISOString());
    wrapper.unmount();
  });

  it("用户自定义区间跨午夜进入成交 Tab 不被覆盖", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 0, 10, 12, 0, 0));
    const wrapper = mountTrades();
    await flushPromises();

    const custom: [number, number] = [new Date(2026, 0, 5, 0, 0, 0, 0).getTime(), new Date(2026, 0, 6, 23, 59, 59, 999).getTime()];
    wrapper.findComponent(NDatePicker).vm.$emit("update:value", custom);
    await flushPromises();

    vi.setSystemTime(new Date(2026, 0, 11, 0, 5, 0));
    await wrapper.setProps({ active: false });
    await flushPromises();
    await wrapper.setProps({ active: true });
    await flushPromises();

    // 自定义区间不被跨日重置覆盖（仍停留在选择器里）。
    expect(wrapper.findComponent(NDatePicker).props("value")).toEqual(custom);
    wrapper.unmount();
  });
});

describe("保护单 Tab 按需加载", () => {
  it("非激活时不请求保护单/换月/合约；切到保护单 Tab 后才请求", async () => {
    const wrapper = await mountTradingDesk();
    expect(requests.filter((url) => url.includes("/api/protective-orders"))).toHaveLength(0);
    expect(requests.filter((url) => url.includes("/api/market/instruments"))).toHaveLength(0);

    await wrapper.get('[data-testid="desk-tab-protective"]').trigger("click");
    await flushPromises();
    await flushPromises();
    expect(requests.some((url) => url.includes("/api/protective-orders"))).toBe(true);
    wrapper.unmount();
  });
});

describe("usePagedList 越界回退提示", () => {
  it("当前页超出范围自动回最后一页，并保留提示（不被递归入口清空）", async () => {
    const list = usePagedList<{ id: number }>();
    list.bind(async (page) => {
      // total=10 时 20/页只有 1 页；请求第 2 页即越界。
      return { rows: [{ id: page }], total: 10 };
    }, "account:1");
    list.page.value = 2;
    await list.load();

    expect(list.page.value).toBe(1);
    expect(list.notice.value).toContain("超出范围");
  });
});

describe("KLineDrawer 周期按钮共享可用集合", () => {
  const trade: TradeListItem = {
    id: 1,
    order_pk: 1,
    quantity: "1",
    price: "3000",
    commission: "0",
    ts: "2026-12-01T09:00:10",
    account_id: 101,
    order_id: "o-1",
    instance_id: "manual",
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    pnl: null,
  };

  it("使用 SymbolView 更新后的后端子集，不残留 DEFAULT 多出的周期", async () => {
    const { setAvailableIntervals } = useKlineInterval();
    setAvailableIntervals([
      { key: "1m", minutes: 1 },
      { key: "30m", minutes: 30 },
    ]);

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/market/bars")) return jsonResponse({ bars: [], source: "e2e" });
        if (url.includes("/api/trading/trades")) return jsonResponse({ trades: [], total: 0 });
        if (url.includes("/api/protective-orders")) {
          return jsonResponse({ protective_orders: [], total: 0 });
        }
        return jsonResponse({});
      }),
    );

    const wrapper = mount(KLineDrawer, {
      props: { show: true, trade, accountId: 101, ownerId: null },
      global: { stubs: { KLineChart: true, TradeDetailModal: true } },
      attachTo: document.body,
    });
    await flushPromises();

    const labels = Array.from(document.body.querySelectorAll(".interval-btn")).map((button) => (button.textContent ?? "").trim());
    expect(labels).toEqual(["1分", "30分"]);

    wrapper.unmount();
    setAvailableIntervals([...DEFAULT_INTERVALS]);
  });

  it("11 月历史成交不在尾部 2000 根时，按 around 拉目标附近 bars 并正常定位", async () => {
    const target: TradeListItem = {
      ...trade,
      id: 301,
      order_pk: 31,
      price: "2860",
      ts: "2026-11-10T09:00:10",
      contract: "rb2601",
    };
    const bars = [
      {
        ts: "2026-11-10T08:59:00",
        open: 2850,
        high: 2865,
        low: 2848,
        close: 2860,
        volume: 1000,
        open_interest: 1000,
      },
      {
        ts: "2026-11-10T09:00:00",
        open: 2860,
        high: 2870,
        low: 2855,
        close: 2864,
        volume: 1200,
        open_interest: 1000,
      },
    ];
    const requests: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        requests.push(url);
        if (url.includes("/api/market/bars")) {
          // 不带 around 只返回 12 月尾部；带 around 才返回 11-10 目标页。
          return jsonResponse({
            bars: url.includes("around=")
              ? bars
              : [
                  {
                    ts: "2026-12-01T09:00:00",
                    open: 3000,
                    high: 3010,
                    low: 2990,
                    close: 3005,
                    volume: 1000,
                    open_interest: 1000,
                  },
                ],
            source: "e2e",
            has_more: url.includes("around=") === false,
          });
        }
        if (url.includes("/api/trading/trades")) return jsonResponse({ trades: [target], total: 501 });
        if (url.includes("/api/protective-orders")) return jsonResponse({ protective_orders: [], total: 0 });
        return jsonResponse({});
      }),
    );

    const wrapper = mount(KLineDrawer, {
      props: { show: true, trade: target, accountId: 101, ownerId: null },
      global: { stubs: { KLineChart: true, TradeDetailModal: true } },
      attachTo: document.body,
    });
    await flushPromises();
    await flushPromises();

    expect(requests.some((url) => url.includes("around="))).toBe(true);
    expect(document.body.querySelector('[data-testid="kline-drawer-range-hint"]')).toBeNull();
    expect(document.body.querySelector('[data-testid="drawer-trade-row-301"]')).not.toBeNull();
    wrapper.unmount();
  });

  it("定位目标 bar 后自动展开成交列表并高亮目标（不依赖点标记）", async () => {
    const target: TradeListItem = {
      ...trade,
      id: 202,
      order_pk: 2,
      price: "2999",
      ts: "2026-12-01T09:01:10",
    };
    const sibling: TradeListItem = {
      ...target,
      id: 203,
      order_pk: 3,
      price: "3004",
      ts: "2026-12-01T09:01:50",
      direction: "SHORT",
      offset: "CLOSE",
      pnl: "120",
    };
    const bars = [
      {
        ts: "2026-11-30T00:00:00",
        open: 2980,
        high: 2995,
        low: 2975,
        close: 2990,
        volume: 1000,
        open_interest: 1000,
      },
      {
        ts: "2026-12-01T00:00:00",
        open: 2992,
        high: 3010,
        low: 2988,
        close: 3008,
        volume: 1500,
        open_interest: 1000,
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/market/bars")) {
          return jsonResponse({ bars, source: "e2e" });
        }
        if (url.includes("/api/trading/trades")) {
          return jsonResponse({ trades: [target, sibling], total: 2 });
        }
        if (url.includes("/api/protective-orders")) {
          return jsonResponse({ protective_orders: [], total: 0 });
        }
        return jsonResponse({});
      }),
    );

    const wrapper = mount(KLineDrawer, {
      props: { show: true, trade: target, accountId: 101, ownerId: null },
      global: { stubs: { KLineChart: true, TradeDetailModal: true } },
      attachTo: document.body,
    });
    await flushPromises();
    await flushPromises();

    expect(document.body.querySelector('[data-testid="kline-drawer-trade-empty"]')).toBeNull();
    expect(document.body.querySelector('[data-testid="drawer-trade-row-203"]')).not.toBeNull();
    expect(document.body.querySelector('[data-testid="drawer-trade-row-202"]')?.className).toContain("targeted");

    wrapper.unmount();
  });
});

describe("工作台资金来源标识（F-97）", () => {
  it("柜台来源：三项指标与持仓浮盈标「柜台」，0 值照常显示", async () => {
    summaryPayload = summary({
      field_sources: { equity: "BROKER", unrealized: "BROKER", margin_used: "BROKER" },
      estimated_fields: [],
    });
    positionsPayload = [position({ float_pnl: "0", float_pnl_source: "BROKER" })];
    const wrapper = await mountTradingDesk();

    expect(wrapper.get('[data-testid="summary-equity-source"]').text()).toBe("（柜台）");
    expect(wrapper.get('[data-testid="summary-unrealized-source"]').text()).toBe("（柜台）");
    expect(wrapper.get('[data-testid="summary-margin-source"]').text()).toBe("（柜台）");
    expect(wrapper.get('[data-testid="position-pnl-source"]').text()).toBe("（柜台）");
    expect(wrapper.get('[data-testid="position-pnl"]').text()).toContain("0.00");
    wrapper.unmount();
  });

  it("估算/未知混合：总权益估算、保证金来源缺失未知、持仓浮盈推导按估算", async () => {
    summaryPayload = summary({
      equity: "98000",
      unrealized: "300",
      margin_used: "12000",
      field_sources: { equity: "ESTIMATE", unrealized: "DAILY_PNL" },
      estimated_fields: ["equity"],
      estimated: true,
    });
    positionsPayload = [position({ float_pnl: "88", float_pnl_source: "DERIVED" })];
    const wrapper = await mountTradingDesk();

    expect(wrapper.get('[data-testid="summary-equity-source"]').text()).toBe("（估算）");
    expect(wrapper.get('[data-testid="summary-unrealized-source"]').text()).toBe("（日切）");
    expect(wrapper.get('[data-testid="summary-margin-source"]').text()).toBe("（未知）");
    expect(wrapper.get('[data-testid="position-pnl-source"]').text()).toBe("（估算）");
    wrapper.unmount();
  });

  it("无柜台资金快照：用最后结算单展示历史资金，并明确标注非实时", async () => {
    summaryPayload = summary({
      equity: "997850.57",
      available: "997850.57",
      margin_used: "0",
      source: "SETTLEMENT",
      funds_available: true,
      funds_as_of: "2026-11-24",
      funds_checked_at: "2026-11-26T01:03:15+00:00",
      field_sources: { equity: "SETTLEMENT", available: "SETTLEMENT", margin_used: "SETTLEMENT" },
    });
    const wrapper = await mountTradingDesk();

    expect(wrapper.get('[data-testid="summary-source"]').text()).toContain("最后结算单");
    expect(wrapper.get('[data-testid="summary-source"]').text()).toContain("历史结算单，非实时资金");
    expect(wrapper.get('[data-testid="funds-as-of"]').text()).toContain("2026-11-24");
    expect(wrapper.get('[data-testid="summary-equity"]').text()).toBe("997,850.57");
    expect(wrapper.get('[data-testid="summary-equity-source"]').text()).toBe("（结算单）");
    expect(wrapper.find('[data-testid="funds-unavailable"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("无柜台资金快照：本地日切不冒充账户总权益", async () => {
    summaryPayload = summary({
      equity: "200000",
      available: "200000",
      source: "LOCAL",
      funds_available: false,
      funds_unavailable_reason: "NO_BROKER_SNAPSHOT",
      daily_pnl_available: true,
      field_sources: {
        equity: "DAILY_PNL",
        realized: "DAILY_PNL",
        unrealized: "DAILY_PNL",
        margin_used: "ESTIMATE",
      },
    });
    const wrapper = await mountTradingDesk();

    expect(wrapper.get('[data-testid="funds-unavailable"]').text()).toContain("柜台资金不可用");
    expect(wrapper.get('[data-testid="summary-equity"]').text()).toBe("--");
    expect(wrapper.get('[data-testid="summary-available"]').text()).toBe("--");
    expect(wrapper.get('[data-testid="summary-margin"]').text()).toBe("--");
    expect(wrapper.get('[data-testid="summary-risk"]').text()).toBe("--");
    expect(wrapper.find('[data-testid="summary-equity-source"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("刷新成功后显示本地「更新于 HH:mm:ss」", async () => {
    const wrapper = await mountTradingDesk();
    expect(wrapper.get('[data-testid="summary-updated-at"]').text()).toMatch(/更新于 \d{2}:\d{2}:\d{2}/);
    wrapper.unmount();
  });
});
