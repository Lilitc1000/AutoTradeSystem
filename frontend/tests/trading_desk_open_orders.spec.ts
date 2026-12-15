/** R-26 挂单 Tab（迁移自旧总览挂单卡）：
 *  - 柜台时间/本地接收时间分列，缺失“未知”；
 *  - 只读作用域隐藏撤单/改单入口，但详情入口始终可用；
 *  - 活动单分页请求带 open=true&page&limit。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Order } from "../src/api/types";
import OpenOrdersTab from "../src/features/trading-desk/components/OpenOrdersTab.vue";
import { jsonResponse } from "./helpers/http";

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

let ordersPayload: Order[] = [];
let requests: string[] = [];

async function mountTab(readOnly: boolean) {
  const pinia = createPinia();
  setActivePinia(pinia);
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.includes("/api/trading/orders")) {
        return jsonResponse({
          orders: ordersPayload,
          total: ordersPayload.length,
          page: 1,
          limit: 20,
        });
      }
      return jsonResponse({});
    }),
  );
  const wrapper = mount(
    {
      components: { OpenOrdersTab, NMessageProvider },
      template: `<n-message-provider><OpenOrdersTab :account-id="1" :owner-id="null" :read-only="readOnly" :active="true" :refresh-token="0" /></n-message-provider>`,
      setup: () => ({ readOnly }),
    },
    { global: { plugins: [pinia] }, attachTo: document.body },
  );
  await flushPromises();
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  ordersPayload = [order()];
  requests = [];
});

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("挂单 Tab 时间展示", () => {
  it("同时展示柜台时间和本地接收时间，柜台时间原样不换算", async () => {
    const wrapper = await mountTab(false);
    const text = wrapper.text();
    expect(text).toContain("柜台时间");
    expect(text).toContain("本地接收时间");
    expect(text).toContain("20261114 09:30:00");
    expect(text).toContain("2026-11-14 01:02");
    expect(requests.some((url) => url.includes("open=true") && url.includes("page=1") && url.includes("limit=20"))).toBe(true);
    wrapper.unmount();
  });

  it("柜台时间字段缺失显示未知；本地接收时间仍可用", async () => {
    ordersPayload = [
      order({
        id: 2,
        order_id: "o-2",
        broker_insert_time: null,
        broker_trading_day: null,
        local_received_at: "2026-11-14T02:03:04",
        created_at: "2026-11-14T02:03:04",
      }),
    ];
    const wrapper = await mountTab(false);
    const text = wrapper.text();
    expect(text).toContain("未知");
    expect(text).toContain("2026-11-14 02:03");
    // 柜台时间缺失时 hover 说明原因，避免与本地接收时间混淆。
    expect(wrapper.find('[title="柜台未回报报单时间时为「未知」，请以本地接收时间为准"]').exists()).toBe(true);
    wrapper.unmount();
  });
});

describe("挂单 Tab 分页与改价提示", () => {
  it("每页条数显示中文而不是英文「/ page」", async () => {
    const wrapper = await mountTab(false);
    expect(wrapper.text()).toContain("20 条/页");
    wrapper.unmount();
  });

  it("改价弹窗说明目标总数量范围、剩余量与 tick 对齐", async () => {
    const wrapper = await mountTab(false);
    await wrapper.get('[data-testid="order-amend-o-1"]').trigger("click");
    await flushPromises();
    const body = document.body.textContent ?? "";
    expect(body).toContain("目标总数量须大于已成交 0 手（原单剩余 1 手）");
    expect(body).toContain("价格按合约最小变动价位（tick）对齐");
    wrapper.unmount();
  });
});

describe("挂单 Tab 只读作用域", () => {
  it("readOnly 时隐藏撤单/改单入口", async () => {
    const wrapper = await mountTab(true);
    expect(wrapper.find('[data-testid="order-cancel-o-1"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="order-amend-o-1"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("可写时渲染撤单/改单入口（改单仅手动限价未成交单）", async () => {
    const wrapper = await mountTab(false);
    expect(wrapper.find('[data-testid="order-cancel-o-1"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="order-amend-o-1"]').exists()).toBe(true);
    wrapper.unmount();
  });
});

describe("挂单 Tab 行详情（R-26）", () => {
  it("readOnly 无写权限时仍可打开只读订单详情", async () => {
    const wrapper = await mountTab(true);
    const detail = wrapper.get('[data-testid="order-detail-o-1"]');
    expect(wrapper.find('[data-testid="order-detail-o-1"]').exists()).toBe(true);
    await detail.trigger("click");
    await flushPromises();
    await flushPromises();

    const body = document.body.textContent ?? "";
    expect(document.body.querySelector('[data-testid="order-detail-body"]')).not.toBeNull();
    expect(body).toContain("订单详情");
    expect(body).toContain("rb2701");
    expect(body).toContain("o-1");
    // 详情只读：仍不存在撤单/改单写入口。
    expect(wrapper.find('[data-testid="order-cancel-o-1"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="order-amend-o-1"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("可写时详情按钮位于行操作最右侧，与撤单/改价并存", async () => {
    const wrapper = await mountTab(false);
    await wrapper.get('[data-testid="order-detail-o-1"]').trigger("click");
    await flushPromises();
    await flushPromises();

    expect(document.body.querySelector('[data-testid="order-detail-body"]')).not.toBeNull();
    expect(wrapper.find('[data-testid="order-cancel-o-1"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="order-amend-o-1"]').exists()).toBe(true);
    wrapper.unmount();
  });
});
