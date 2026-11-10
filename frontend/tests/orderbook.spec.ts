/** 五档盘口（F-70）：中间价行与档位行必须同一套三列结构（标签/价格/量列）。 */
import { describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import OrderBook from "../src/components/OrderBook.vue";
import type { QuoteSnapshot } from "../src/api/market";

const QUOTE: QuoteSnapshot = {
  symbol: "ag",
  contract: "ag2702",
  ts: "2026-11-10T01:17:15",
  last: "12666",
  pre_settlement: "12610",
  change_pct: -0.44,
  open: "12700",
  high: "12710",
  low: "12600",
  volume: "278235",
  open_interest: "249137",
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

  it("涨幅缺失显示 --，不补假数据", () => {
    const wrapper = mount(OrderBook, { props: { quote: { ...QUOTE, change_pct: null } } });
    expect(wrapper.find(".ob-last .ob-pct").text()).toBe("--");
    expect(wrapper.find(".ob-last .ob-pct").classes()).toContain("text-flat");
  });

  it("1 档深度：ask/bid 行用显式类，买盘不再依赖行号/档位数量着卖盘色", () => {
    const wrapper = mount(OrderBook, {
      props: {
        quote: { ...QUOTE, asks: [["12667", "23"]], bids: [["12665", "8"]] },
      },
    });
    const rows = wrapper.findAll(".ob-row");
    expect(rows).toHaveLength(2);
    expect(rows[0].classes()).toContain("ask-row");
    expect(rows[0].classes()).not.toContain("bid-row");
    expect(rows[1].classes()).toContain("bid-row");
    expect(rows[1].classes()).not.toContain("ask-row");
    // 方向色由行类 CSS 承担（不再用模板 text-up/text-down），1 档买盘仍归属 bid-row
    expect(rows[0].find(".ob-price").classes()).not.toContain("text-up");
    expect(rows[1].find(".ob-price").classes()).not.toContain("text-down");
    expect(rows[1].find(".ob-bar").exists()).toBe(true);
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
});
