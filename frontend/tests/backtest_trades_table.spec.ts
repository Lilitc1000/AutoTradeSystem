/** 回测交易明细表：9 列结构完整性（末列「盈亏」）。
 *
 *  列宽/横滚属布局几何，jsdom 不计算样式，由 `backtest_cost.spec.ts`
 *  在真实 Chromium 的 1440/1100/900/760 下断言。
 */

import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import type { BacktestTrade } from "../src/api/backtest";
import BacktestTradesTable from "../src/features/backtest/components/BacktestTradesTable.vue";

const TABLE_TRADE: BacktestTrade = {
  symbol: "rb",
  contract: "rb2701",
  direction: "LONG",
  offset: "OPEN",
  quantity: "2",
  price: "3800",
  commission: "12.34",
  pnl: "24.00",
  ts: "2026-10-10T09:05:00+08:00",
  slippage_cost: "5.00",
  fee_detail: null,
};

function mountTable() {
  return mount(BacktestTradesTable, {
    props: {
      items: [TABLE_TRADE],
      total: 1,
      loading: false,
      error: null,
      page: 1,
      pageSize: 100,
    },
  });
}

describe("回测交易明细表列结构", () => {
  it("表头 9 列，末列「盈亏」", () => {
    const wrapper = mountTable();
    const headers = wrapper.get(".trade-head-row").findAll("span");
    expect(headers).toHaveLength(9);
    expect(headers[8].text()).toBe("盈亏");
    wrapper.unmount();
  });

  it("数据行同样 9 列，末列盈亏有独立标识", () => {
    const wrapper = mountTable();
    const row = wrapper.get('[data-testid="backtest-trade-row"]');
    expect(row.element.children).toHaveLength(9);
    const pnl = wrapper.get('[data-testid="backtest-trade-pnl"]');
    expect(pnl.text()).toBe("24");
    expect(row.element.children[8].getAttribute("data-testid")).toBe("backtest-trade-pnl");
    wrapper.unmount();
  });
});
