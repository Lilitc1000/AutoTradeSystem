/** OrderPanel 手工报单异步拒单回显：成功派发 signal_id；匹配错误撤回成功并显示同一文案。 */

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { QuoteSnapshot } from "../src/api/market";
import OrderPanel from "../src/components/OrderPanel.vue";
import {
  MANUAL_ORDER_STATUS_ERROR_EVENT,
  MANUAL_ORDER_SUBMITTED_EVENT,
  type ManualOrderStatusErrorDetail,
  type ManualOrderSubmittedDetail,
} from "../src/components/orderStatusNotice";
import { clickButtonByText } from "./helpers/ui";

const asyncOrderMocks = vi.hoisted(() => ({
  manualOrder: { placeManualOrder: vi.fn() },
  message: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock("../src/api/manual_order", () => ({ placeManualOrder: asyncOrderMocks.manualOrder.placeManualOrder }));
vi.mock("naive-ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("naive-ui")>();
  return { ...actual, useMessage: () => asyncOrderMocks.message };
});

function asyncOrderQuote(): QuoteSnapshot {
  return {
    symbol: "rb",
    contract: "rb2701",
    ts: new Date().toISOString(),
    last: "3081",
    pre_settlement: "3067",
    change_pct: 0.46,
    source: "ctp",
    quality: "executable",
    environment: "SIM",
    depth_levels: 1,
    bid1: "3080",
    ask1: "3081",
    bids: [["3080", "50"]],
    asks: [["3081", "20"]],
    live: true,
  };
}

function mountAsyncOrderPanel(): VueWrapper {
  return mount(OrderPanel, {
    attachTo: document.body,
    props: {
      contract: "rb2701",
      quote: asyncOrderQuote(),
      environment: "SIM",
      positions: [],
      accountId: 1,
      positionSource: "BROKER",
      brokerOk: true,
      closeContracts: [],
    },
  });
}

afterEach(() => {
  document.body.innerHTML = "";
  asyncOrderMocks.manualOrder.placeManualOrder.mockReset();
  asyncOrderMocks.message.success.mockReset();
  asyncOrderMocks.message.error.mockReset();
  asyncOrderMocks.message.warning.mockReset();
  asyncOrderMocks.message.info.mockReset();
});

describe("OrderPanel 手工报单异步拒单", () => {
  it("成功返回 signal_id 时派发受理事件；匹配的错误事件撤回成功提示并显示同一文案", async () => {
    asyncOrderMocks.manualOrder.placeManualOrder.mockResolvedValue({
      signal_id: "manual-sig-1",
      plans: [{ offset: "OPEN", quantity: "1" }],
    });
    const submitted: ManualOrderSubmittedDetail[] = [];
    const onSubmitted = (event: Event) => submitted.push((event as CustomEvent<ManualOrderSubmittedDetail>).detail);
    window.addEventListener(MANUAL_ORDER_SUBMITTED_EVENT, onSubmitted);
    const wrapper = mountAsyncOrderPanel();

    await wrapper.get('[data-testid="order-open-long"]').trigger("click");
    clickButtonByText("确认提交").click();
    await flushPromises();
    await flushPromises();

    expect(asyncOrderMocks.manualOrder.placeManualOrder).toHaveBeenCalledWith(expect.objectContaining({ account_id: 1, contract: "rb2701" }));
    expect(submitted).toEqual([{ account_id: 1, signal_id: "manual-sig-1", contract: "rb2701" }]);
    expect(wrapper.text()).toContain("已提交，执行结果见成交回流");
    expect(wrapper.find('[data-testid="order-error"]').exists()).toBe(false);

    // 不匹配的 signal_id：忽略，不清成功提示。
    window.dispatchEvent(
      new CustomEvent<ManualOrderStatusErrorDetail>(MANUAL_ORDER_STATUS_ERROR_EVENT, {
        detail: { account_id: 1, signal_id: "manual-other", contract: "rb2701", error_code: "QUOTE_UNAVAILABLE", message: "其他报单失败" },
      }),
    );
    await flushPromises();
    expect(wrapper.text()).toContain("已提交，执行结果见成交回流");
    expect(wrapper.find('[data-testid="order-error"]').exists()).toBe(false);

    // 匹配的 signal_id：清 resultMsg，errorMsg 显示 Notifier 派发的同一可读文案。
    const readable = "rb2701：实时行情不可用，报单已被拒绝（错误码：QUOTE_UNAVAILABLE）；请等待行情恢复后重新下单；本次未报入柜台";
    window.dispatchEvent(
      new CustomEvent<ManualOrderStatusErrorDetail>(MANUAL_ORDER_STATUS_ERROR_EVENT, {
        detail: { account_id: 1, signal_id: "manual-sig-1", contract: "rb2701", error_code: "QUOTE_UNAVAILABLE", message: readable },
      }),
    );
    await flushPromises();
    expect(wrapper.text()).not.toContain("已提交，执行结果见成交回流");
    const errorText = wrapper.get('[data-testid="order-error"]').text();
    expect(errorText).toContain("实时行情不可用，报单已被拒绝");
    expect(errorText).toContain("QUOTE_UNAVAILABLE");
    expect(errorText).toContain("请等待行情恢复后重新下单");
    window.removeEventListener(MANUAL_ORDER_SUBMITTED_EVENT, onSubmitted);
    wrapper.unmount();
  });

  it("成功响应无 signal_id 时不派发受理事件（旧后端不启用异步拒单监听）", async () => {
    asyncOrderMocks.manualOrder.placeManualOrder.mockResolvedValue({ plans: [] });
    const submitted: ManualOrderSubmittedDetail[] = [];
    const onSubmitted = (event: Event) => submitted.push((event as CustomEvent<ManualOrderSubmittedDetail>).detail);
    window.addEventListener(MANUAL_ORDER_SUBMITTED_EVENT, onSubmitted);
    const wrapper = mountAsyncOrderPanel();

    await wrapper.get('[data-testid="order-open-long"]').trigger("click");
    clickButtonByText("确认提交").click();
    await flushPromises();
    await flushPromises();

    expect(submitted).toEqual([]);
    expect(wrapper.text()).toContain("已提交，执行结果见成交回流");
    window.removeEventListener(MANUAL_ORDER_SUBMITTED_EVENT, onSubmitted);
    wrapper.unmount();
  });
});
