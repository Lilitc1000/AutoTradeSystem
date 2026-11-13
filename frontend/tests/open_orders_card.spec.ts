/** P2-05 当前挂单卡：柜台时间与本地接收时间分列展示，缺失“未知”。 */

import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import OpenOrdersCard from "../src/components/OpenOrdersCard.vue";
import type { Order } from "../src/api/types";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function order(overrides: Partial<Order> = {}): Order {
  return {
    id: 1,
    order_id: "o-1",
    instance_id: "manual",
    signal_id: null,
    contract: "rb2701",
    symbol: "rb",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price_type: "LIMIT",
    limit_price: "3000",
    status: "SUBMITTED",
    filled_quantity: "0",
    avg_fill_price: null,
    reject_reason: null,
    broker_insert_time: "09:30:00",
    broker_trading_day: "20261114",
    local_received_at: "2026-11-14T01:02:03",
    created_at: "2026-11-14T01:02:03",
    updated_at: "2026-11-14T01:02:03",
    ...overrides,
  };
}

function mountCard(orders: Order[]) {
  return mount(OpenOrdersCard, {
    props: {
      orders,
      noAccount: false,
      error: null,
      cancellingId: null,
      loading: false,
      readOnly: true,
    },
  });
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("OpenOrdersCard 时间展示（P2-05）", () => {
  it("同时展示柜台时间和本地接收时间，柜台时间原样不换算", () => {
    const wrapper = mountCard([order()]);
    const text = wrapper.text();
    expect(text).toContain("柜台时间");
    expect(text).toContain("本地接收时间");
    expect(text).toContain("20261114 09:30:00");
    expect(text).toContain("2026-11-14 01:02");
    wrapper.unmount();
  });

  it("柜台时间字段缺失显示未知；本地接收时间仍可用", () => {
    const wrapper = mountCard([
      order({
        id: 2,
        order_id: "o-2",
        broker_insert_time: null,
        broker_trading_day: null,
        local_received_at: "2026-11-14T02:03:04",
        created_at: "2026-11-14T02:03:04",
      }),
    ]);
    const text = wrapper.text();
    expect(text).toContain("未知");
    expect(text).toContain("2026-11-14 02:03");
    wrapper.unmount();
  });
});
