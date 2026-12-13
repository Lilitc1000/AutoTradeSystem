/** 成交详情：柜台时间与本地接收时间分开显示；缺失“未知”。 */

import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TradeDetail } from "../src/api/trades";

const detailApi = vi.hoisted(() => ({ detail: vi.fn() }));

vi.mock("../src/api/trades", () => ({
  tradesApi: { detail: detailApi.detail },
}));

import TradeDetailModal from "../src/components/TradeDetailModal.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

const BASE: TradeDetail = {
  id: 101,
  account_id: 1,
  order_id: "ORD-1",
  instance_id: "manual",
  symbol: "rb",
  contract: "rb2701",
  direction: "LONG",
  offset: "OPEN",
  quantity: "2",
  price: "3000",
  commission: "2.5",
  trade_id: "T-1",
  trade_date: "20261110",
  ts: "2026-11-10T09:01:20+00:00",
  broker_insert_time: "09:30:00",
  broker_trading_day: "20261110",
  local_received_at: "2026-11-10T09:01:25",
  created_at: "2026-11-10T09:01:25",
  pnl: null,
  pnl_source: "not_applicable",
  unknown_fields: ["pnl"],
};

async function mountOpen(detail: TradeDetail): Promise<ReturnType<typeof mount>> {
  detailApi.detail.mockResolvedValue(detail);
  const wrapper = mount(TradeDetailModal, {
    attachTo: document.body,
    props: { show: false, tradeId: null },
  });
  await wrapper.setProps({ show: true, tradeId: detail.id });
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  detailApi.detail.mockReset();
});

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("TradeDetailModal 时间展示", () => {
  it("柜台时间原样展示，本地接收时间单独展示", async () => {
    const wrapper = await mountOpen(BASE);
    const text = document.body.textContent ?? "";
    expect(text).toContain("成交时间");
    expect(text).toContain("柜台时间");
    expect(text).toContain("本地接收时间");
    // 成交 ts 是 UTC aware：CST 下必须显示 17:01，而不是 09:01。
    expect(text).toContain("2026-11-10 17:01:20");
    expect(text).toContain("20261110 09:30:00");
    expect(text).toContain("2026-11-10 09:01:25");
    expect(detailApi.detail).toHaveBeenCalledWith(101);
    wrapper.unmount();
  });

  it("柜台时间/本地接收时间缺失显示未知", async () => {
    const wrapper = await mountOpen({
      ...BASE,
      broker_insert_time: null,
      broker_trading_day: null,
      local_received_at: null,
      created_at: null,
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("未知");
    wrapper.unmount();
  });

  it("挂载时 show/tradeId 已为真也立即加载（懒挂载抽屉场景）", async () => {
    detailApi.detail.mockResolvedValue(BASE);
    const wrapper = mount(TradeDetailModal, {
      attachTo: document.body,
      props: { show: true, tradeId: BASE.id },
    });
    await flushPromises();
    expect(detailApi.detail).toHaveBeenCalledWith(BASE.id);
    expect(document.body.textContent ?? "").toContain("rb2701");
    wrapper.unmount();
  });
});
