/** 挂单 Tab 批量撤单测试：行选择、撤所选/撤全部范围（含合约筛选）、202/错误处理、只读禁用。 */

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { NDataTable, NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Order } from "../src/api/types";
import OpenOrdersTab from "../src/features/trading-desk/components/OpenOrdersTab.vue";
import { jsonResponse } from "./helpers/http";
import { ResizeObserverStub, openOrderFixture } from "./helpers/open_orders";
import { clickButtonByText as buttonByText } from "./helpers/ui";

let ordersPayload: Order[] = [];
let orderQueries: string[] = [];
let batchCalls: Array<{ url: string; body: Record<string, unknown> }> = [];
let batchStatus = 202;
let batchBody: unknown = {
  account_id: 1,
  modes: { effective: "SUSPEND_OPEN", global: "ACTIVE", account: "SUSPEND_OPEN" },
  accepted: [{ order_id: "o-1", status: "CANCEL_REQUESTED", outbox_id: "ob-1" }],
  skipped: [],
};

async function mountBatchTab(options: { readOnly?: boolean; accountId?: number | null } = {}): Promise<VueWrapper> {
  ordersPayload = options.accountId === null ? [] : [openOrderFixture(), openOrderFixture({ id: 2, order_id: "o-2", contract: "hc2701", symbol: "hc" })];
  orderQueries = [];
  batchCalls = [];
  const readOnly = options.readOnly ?? false;
  const accountId = options.accountId === undefined ? 1 : options.accountId;
  const pinia = createPinia();
  setActivePinia(pinia);
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const pathname = new URL(url, "http://127.0.0.1").pathname;
      if (pathname === "/api/trading/orders") {
        orderQueries.push(url);
        return jsonResponse({ orders: ordersPayload, total: ordersPayload.length, page: 1, limit: 20 });
      }
      if (pathname === "/api/trade-guard/batch-cancel") {
        batchCalls.push({ url, body: init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {} });
        return jsonResponse(batchBody, batchStatus);
      }
      return jsonResponse({});
    }),
  );
  const wrapper = mount(
    {
      components: { OpenOrdersTab, NMessageProvider },
      template: `<n-message-provider><OpenOrdersTab :account-id="accountId" :owner-id="null" :read-only="readOnly" :active="true" :refresh-token="0" /></n-message-provider>`,
      setup: () => ({ accountId, readOnly }),
    },
    { global: { plugins: [pinia] }, attachTo: document.body },
  );
  await flushPromises();
  await flushPromises();
  return wrapper;
}

async function selectOrders(wrapper: VueWrapper, ids: string[]): Promise<void> {
  wrapper.findComponent(NDataTable).vm.$emit("update:checkedRowKeys", ids);
  await flushPromises();
}

beforeEach(() => {
  batchStatus = 202;
  batchBody = {
    account_id: 1,
    modes: { effective: "SUSPEND_OPEN", global: "ACTIVE", account: "SUSPEND_OPEN" },
    accepted: [{ order_id: "o-1", status: "CANCEL_REQUESTED", outbox_id: "ob-1" }],
    skipped: [],
  };
});

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("挂单批量撤单", () => {
  it("撤所选：确认显示笔数与订单；202 后清选择并刷新，保留逐行撤单入口", async () => {
    const wrapper = await mountBatchTab();
    expect(wrapper.find('[data-testid="order-cancel-o-1"]').exists()).toBe(true);
    expect((wrapper.get('[data-testid="open-orders-cancel-selected"]').element as HTMLButtonElement).disabled).toBe(true);

    await selectOrders(wrapper, ["o-1"]);
    expect(wrapper.text()).toContain("已选 1 笔");
    await wrapper.get('[data-testid="open-orders-cancel-selected"]').trigger("click");
    await flushPromises();
    expect(document.body.textContent).toContain("将撤销所选 1 笔挂单");
    expect(document.body.querySelector('[data-testid="batch-cancel-orders"]')?.textContent).toContain("rb2701 多开仓 1 手");
    expect(batchCalls).toHaveLength(0);

    buttonByText("确认撤单").click();
    await flushPromises();
    await flushPromises();
    await flushPromises();

    expect(batchCalls).toHaveLength(1);
    expect(batchCalls[0]?.body).toEqual({ account_id: 1, order_ids: ["o-1"], reason: "user_batch_cancel_selected" });
    const text = document.body.textContent ?? "";
    expect(text).toContain("撤单已提交：1 笔");
    expect(text).toContain("等待柜台确认");
    expect(text).not.toContain("撤单已撤销");
    // 清选择 + 刷新：已选提示消失，按钮恢复禁用，GET 次数增加。
    expect(wrapper.text()).not.toContain("已选 ");
    expect((wrapper.get('[data-testid="open-orders-cancel-selected"]').element as HTMLButtonElement).disabled).toBe(true);
    expect(orderQueries.length).toBeGreaterThanOrEqual(2);
    expect(wrapper.find('[data-testid="order-cancel-o-1"]').exists()).toBe(true);
    wrapper.unmount();
  });

  it("未筛选撤全部：不传 order_ids/contract，确认显示全部活动挂单数量", async () => {
    const wrapper = await mountBatchTab();
    await wrapper.get('[data-testid="open-orders-cancel-all"]').trigger("click");
    await flushPromises();
    const summary = document.body.querySelector('[data-testid="batch-cancel-summary"]')?.textContent ?? "";
    expect(summary).toContain("当前账号全部活动挂单，共 2 笔");
    expect(summary).toContain("全部合约");

    buttonByText("确认撤单").click();
    await flushPromises();
    await flushPromises();
    expect(batchCalls[0]?.body).toEqual({ account_id: 1, reason: "user_batch_cancel_all" });
    expect(batchCalls[0]?.body).not.toHaveProperty("order_ids");
    expect(batchCalls[0]?.body).not.toHaveProperty("contract");
    wrapper.unmount();
  });

  it("已应用合约筛选：撤全部只传 contract，确认范围限定该合约，不默默撤筛选外订单", async () => {
    const wrapper = await mountBatchTab();
    const filterInput = wrapper.get('[data-testid="open-orders-contract-filter"] input');
    await filterInput.setValue("rb2701");
    await wrapper.get('[data-testid="open-orders-contract-filter"]').trigger("keyup.enter");
    await flushPromises();
    await flushPromises();
    expect(orderQueries.some((url) => url.includes("contract=rb2701") && url.includes("open=true"))).toBe(true);

    await wrapper.get('[data-testid="open-orders-cancel-all"]').trigger("click");
    await flushPromises();
    const summary = document.body.querySelector('[data-testid="batch-cancel-summary"]')?.textContent ?? "";
    expect(summary).toContain("合约「rb2701」");
    expect(summary).toContain("共 2 笔");
    expect(summary).toContain("其他合约不受影响");

    buttonByText("确认撤单").click();
    await flushPromises();
    await flushPromises();
    expect(batchCalls[0]?.body).toEqual({ account_id: 1, contract: "rb2701", reason: "user_batch_cancel_all" });
    expect(batchCalls[0]?.body).not.toHaveProperty("order_ids");
    wrapper.unmount();
  });

  it("批量撤单失败：弹窗内显示可读中文与恢复指引，不显示 API 原文，不清选择", async () => {
    batchStatus = 409;
    batchBody = { detail: { code: "TRADE_GUARD_HALT_ALL", message: "交易保护：已全部暂停，禁止新报单" } };
    const wrapper = await mountBatchTab();
    await selectOrders(wrapper, ["o-1"]);
    await wrapper.get('[data-testid="open-orders-cancel-selected"]').trigger("click");
    await flushPromises();
    buttonByText("确认撤单").click();
    await flushPromises();
    await flushPromises();
    await flushPromises();

    expect(batchCalls).toHaveLength(1);
    const alert = document.body.querySelector('[data-testid="batch-cancel-error"]')?.textContent ?? "";
    expect(alert).toContain("交易保护：已全部暂停，禁止新报单");
    expect(alert).toContain("顶栏「交易保护」");
    expect(alert).not.toContain("API /api");
    expect(document.body.textContent).not.toContain("撤单已提交：");
    // 失败保留有效选择（刷新后仍在），用户可重试或调整。
    expect(wrapper.text()).toContain("已选 1 笔");
    expect(orderQueries.length).toBeGreaterThanOrEqual(2);
    wrapper.unmount();
  });

  it("只读作用域 / 无账号：批量按钮禁用，不出现行选择", async () => {
    const readonly = await mountBatchTab({ readOnly: true });
    expect((readonly.get('[data-testid="open-orders-cancel-selected"]').element as HTMLButtonElement).disabled).toBe(true);
    expect((readonly.get('[data-testid="open-orders-cancel-all"]').element as HTMLButtonElement).disabled).toBe(true);
    expect(
      readonly
        .findComponent(NDataTable)
        .props("columns")
        .some((column) => (column as { type?: string }).type === "selection"),
    ).toBe(false);
    readonly.unmount();

    document.body.innerHTML = "";
    const noAccount = await mountBatchTab({ accountId: null });
    expect((noAccount.get('[data-testid="open-orders-cancel-selected"]').element as HTMLButtonElement).disabled).toBe(true);
    expect((noAccount.get('[data-testid="open-orders-cancel-all"]').element as HTMLButtonElement).disabled).toBe(true);
    await noAccount.get('[data-testid="open-orders-cancel-all"]').trigger("click");
    await flushPromises();
    expect(batchCalls).toHaveLength(0);
    noAccount.unmount();
  });
});
