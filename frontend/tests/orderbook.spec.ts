/** 五档盘口（F-70）：档位行与中间价行同一套三列结构；档数只认当前源。 */
import { describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import OrderBook from "../src/components/OrderBook.vue";
import type { QuoteSnapshot } from "../src/api/market";

/** 快照时间必须贴近 now：展示层按 ts 降级（>60s 延迟、>600s 过期），固定旧时间会误判过期。 */
const TS = new Date().toISOString();

const QUOTE: QuoteSnapshot = {
  symbol: "ag",
  contract: "ag2702",
  ts: TS,
  last: "12666",
  pre_settlement: "12610",
  change_pct: -0.44,
  open: "12700",
  high: "12710",
  low: "12600",
  volume: "278235",
  open_interest: "249137",
  source: "ctp",
  quality: "executable",
  environment: "LIVE",
  depth_levels: 5,
  bids: [
    ["12665", "8"],
    ["12664", "10"],
    ["12663", "21"],
    ["12662", "10"],
    ["12661", "17"],
  ],
  asks: [
    ["12667", "23"],
    ["12668", "13"],
    ["12669", "8"],
    ["12670", "16"],
    ["12671", "19"],
  ],
  live: true,
};

describe("OrderBook 五档", () => {
  it("中间价行三段结构：最新标签 / 价格 / 涨幅（与档位行同列）", () => {
    const wrapper = mount(OrderBook, { props: { quote: QUOTE } });
    const rows = wrapper.findAll(".ob-row");
    expect(rows).toHaveLength(10);
    // 档位行：标签/价格/数量 + 量条（量条绝对定位）
    expect(rows[0].find(".ob-label").text()).toBe("卖5");
    expect(rows[0].find(".ob-price").text()).toBe("12,671.00");

    const mid = wrapper.find(".ob-last");
    expect(mid.find(".ob-label").text()).toBe("最新");
    expect(mid.find(".ob-last-price").text()).toBe("12,666.00");
    expect(mid.find(".ob-pct").text()).toBe("-0.44%");
    // 价格与涨幅是两个独立列（CSS gap 提供间距，不靠拼接字符串）
    expect(mid.findAll("span")).toHaveLength(3);
  });

  it("涨跌色沿用 changeClass：负涨跌为绿色", () => {
    const wrapper = mount(OrderBook, { props: { quote: QUOTE } });
    expect(wrapper.find(".ob-last .ob-pct").classes()).toContain("text-down");
    expect(wrapper.find(".ob-last .ob-last-price").classes()).toContain("text-down");
  });

  it("基准缺失时涨幅为 --（不用昨收回退）", () => {
    const wrapper = mount(OrderBook, {
      props: { quote: { ...QUOTE, pre_settlement: null, prev_close: "12600" } },
    });
    expect(wrapper.find(".ob-last .ob-pct").text()).toBe("--");
    expect(wrapper.find(".ob-last .ob-pct").classes()).toContain("text-flat");
  });

  it("1 档深度：只渲染 1 档真实档位，其余占位 --（不补 TQ 五档）", () => {
    const wrapper = mount(OrderBook, {
      props: {
        quote: {
          ...QUOTE,
          depth_levels: 1,
          asks: [["12667", "23"]],
          bids: [["12665", "8"]],
        },
      },
    });
    const rows = wrapper.findAll(".ob-row");
    // 固定 5 档网格：不足档位用占位行保持列对齐
    expect(rows).toHaveLength(10);
    const placeholders = wrapper.findAll(".ob-placeholder");
    expect(placeholders).toHaveLength(8);

    const askRows = wrapper.findAll(".ob-row.ask-row");
    const bidRows = wrapper.findAll(".ob-row.bid-row");
    expect(askRows).toHaveLength(5);
    expect(bidRows).toHaveLength(5);
    // 卖1（最后一行卖档）/买1（第一行买档）有真实价，其余 --
    expect(askRows[4].find(".ob-price").text()).toBe("12,667.00");
    expect(askRows[0].find(".ob-price").text()).toBe("--");
    expect(bidRows[0].find(".ob-price").text()).toBe("12,665.00");
    expect(bidRows[1].find(".ob-price").text()).toBe("--");
    // 方向色由行类 CSS 承担，1 档买盘仍归属 bid-row
    expect(askRows[4].find(".ob-price").classes()).not.toContain("text-up");
    expect(bidRows[0].find(".ob-price").classes()).not.toContain("text-down");
    expect(bidRows[0].find(".ob-bar").exists()).toBe(true);
    // 说明：不跨源补档
    expect(wrapper.get('[data-testid="orderbook-note"]').text()).toContain("仅 1 档");
  });

  it("depth_levels 与实际数组不一致时取实际档位（不超出真实数据）", () => {
    const wrapper = mount(OrderBook, {
      props: {
        quote: { ...QUOTE, depth_levels: 5, bids: [["12665", "8"]], asks: [["12667", "23"]] },
      },
    });
    expect(wrapper.findAll(".ob-placeholder")).toHaveLength(8);
  });

  it("5 档深度：每一行都带对应方向类（不按第 7 行切色）", () => {
    const wrapper = mount(OrderBook, { props: { quote: QUOTE } });
    const rows = wrapper.findAll(".ob-row");
    for (const row of rows.slice(0, 5)) {
      expect(row.classes()).toContain("ask-row");
      expect(row.classes()).not.toContain("bid-row");
    }
    for (const row of rows.slice(5)) {
      expect(row.classes()).toContain("bid-row");
      expect(row.classes()).not.toContain("ask-row");
    }
  });

  it("行情不可用：价格与涨幅 --，不渲染任何档位，说明原因", () => {
    const wrapper = mount(OrderBook, {
      props: {
        quote: {
          ...QUOTE,
          quality: "unavailable",
          quote_unavailable_reason: "CTP_NO_TICK",
        },
      },
    });
    expect(wrapper.find(".ob-last .ob-last-price").text()).toBe("--");
    expect(wrapper.find(".ob-last .ob-pct").text()).toBe("--");
    expect(wrapper.findAll(".ob-row")).toHaveLength(0);
    expect(wrapper.get('[data-testid="orderbook-note"]').text()).toContain("无盘口");
  });

  it("无快照（quote=null）：显示「暂无行情」占位，不渲染档位", () => {
    const wrapper = mount(OrderBook, { props: { quote: null } });
    expect(wrapper.get('[data-testid="orderbook-empty"]').text()).toBe("暂无行情");
    expect(wrapper.findAll(".ob-row")).toHaveLength(0);
  });

  it("无盘口（levels=0）：显示无盘口说明", () => {
    const wrapper = mount(OrderBook, {
      props: { quote: { ...QUOTE, depth_levels: 0, bids: [], asks: [] } },
    });
    expect(wrapper.findAll(".ob-row")).toHaveLength(0);
    expect(wrapper.get('[data-testid="orderbook-note"]').text()).toContain("无盘口深度");
  });
});
