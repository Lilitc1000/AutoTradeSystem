/** 下单/平仓错误路径：交易保护拦截必须显示可读中文 + 恢复指引，绝不误报成功。 */

import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CloseTaskError } from "../src/api/manual_close";
import type { QuoteSnapshot } from "../src/api/market";
import type { Position } from "../src/api/types";
import OrderConfirmModal from "../src/components/OrderConfirmModal.vue";
import OrderPanel from "../src/components/OrderPanel.vue";

const guardMocks = vi.hoisted(() => ({
  close: { create: vi.fn(), get: vi.fn() },
  manualOrder: { placeManualOrder: vi.fn() },
  message: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));
vi.mock("../src/api/manual_close", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/manual_close")>();
  return { ...actual, closeTaskApi: guardMocks.close };
});
vi.mock("../src/api/manual_order", () => ({ placeManualOrder: guardMocks.manualOrder.placeManualOrder }));
vi.mock("naive-ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("naive-ui")>();
  return { ...actual, useMessage: () => guardMocks.message };
});

const { close: closeApi, manualOrder: manualOrderApi, message: messageMock } = guardMocks;

const GUARD_QUOTE: QuoteSnapshot = {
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

function guardPosition(direction: "LONG" | "SHORT", quantity: string): Position {
  return {
    id: 1,
    instance_id: "broker",
    contract: "rb2701",
    symbol: "rb",
    direction,
    quantity,
    today_quantity: quantity,
    yesterday_quantity: "0",
    avg_price: "3000",
    updated_at: null,
    source: "BROKER",
  };
}

function guardBodyButton(text: string): HTMLButtonElement {
  const button = Array.from(document.body.querySelectorAll("button")).find((item) => item.textContent?.trim() === text);
  if (!button) throw new Error(`未找到按钮：${text}`);
  return button;
}

function mountGuardPanel(positions: Position[]) {
  return mount(OrderPanel, {
    attachTo: document.body,
    props: {
      contract: "rb2701",
      quote: GUARD_QUOTE,
      environment: "SIM",
      positions,
      accountId: 1,
      positionSource: "BROKER",
      brokerOk: true,
      closeContracts: [],
    },
  });
}

afterEach(() => {
  document.body.innerHTML = "";
  manualOrderApi.placeManualOrder.mockReset();
  closeApi.create.mockReset();
  closeApi.get.mockReset();
  messageMock.success.mockReset();
  messageMock.error.mockReset();
  messageMock.warning.mockReset();
  messageMock.info.mockReset();
});

describe("OrderPanel 交易保护阻断", () => {
  it("开仓被全部暂停拦截：确认框内显示中文原因 + 恢复指引；不提示成功", async () => {
    manualOrderApi.placeManualOrder.mockRejectedValue(
      new Error('API /api/trading/orders -> 409: {"detail":{"code":"TRADE_GUARD_HALT_ALL","message":"交易保护：已全部暂停，禁止新报单；撤单仍允许"}}'),
    );
    const wrapper = mountGuardPanel([]);

    await wrapper.get('[data-testid="order-open-long"]').trigger("click");
    guardBodyButton("确认提交").click();
    await flushPromises();
    await flushPromises();

    const error = document.body.querySelector('[data-testid="order-confirm-error"]')?.textContent ?? "";
    expect(error).toContain("交易保护：已全部暂停，禁止新报单");
    expect(error).toContain("顶栏「交易保护」");
    expect(error).not.toContain("API /api");
    expect(error).not.toContain("[object Object]");
    expect(messageMock.success).not.toHaveBeenCalled();
    expect(wrapper.findComponent(OrderConfirmModal).props("show")).toBe(true);
    expect(wrapper.text()).not.toContain("已提交，执行结果见成交回流");
    wrapper.unmount();
  });

  it("柜台拒绝报单（BROKER_REJECTED）：确认框内显示柜台原因 + 核对/重新下单指引，不提示成功", async () => {
    const reason = "柜台拒绝报单：资金不足；请核对限价/交易时段/资金/持仓后重新下单";
    manualOrderApi.placeManualOrder.mockRejectedValue(
      new Error(`API /api/trading/orders -> 409: ${JSON.stringify({ detail: { code: "BROKER_REJECTED", message: reason } })}`),
    );
    const wrapper = mountGuardPanel([]);

    await wrapper.get('[data-testid="order-open-long"]').trigger("click");
    guardBodyButton("确认提交").click();
    await flushPromises();
    await flushPromises();

    const error = document.body.querySelector('[data-testid="order-confirm-error"]')?.textContent ?? "";
    expect(error).toContain(reason);
    expect(error).toContain("具体原因以柜台回报为准");
    expect(error).not.toContain("API /api");
    expect(messageMock.success).not.toHaveBeenCalled();
    expect(wrapper.findComponent(OrderConfirmModal).props("show")).toBe(true);
    wrapper.unmount();
  });

  it("合约主数据校验拦截（限价越界）：确认框内显示中文与调整指引，不提示成功", async () => {
    manualOrderApi.placeManualOrder.mockRejectedValue(
      new Error('API /api/trading/orders -> 422: {"detail":{"code":"LIMIT_PRICE_OUT_OF_BOUNDS","message":"限价超出合约涨跌停范围"}}'),
    );
    const wrapper = mountGuardPanel([]);

    await wrapper.get('[data-testid="order-open-long"]').trigger("click");
    guardBodyButton("确认提交").click();
    await flushPromises();
    await flushPromises();

    const error = document.body.querySelector('[data-testid="order-confirm-error"]')?.textContent ?? "";
    expect(error).toContain("限价超出合约涨跌停范围");
    expect(error).toContain("调整限价");
    expect(error).not.toContain("API /api");
    expect(messageMock.success).not.toHaveBeenCalled();
    expect(wrapper.findComponent(OrderConfirmModal).props("show")).toBe(true);
    wrapper.unmount();
  });

  it("平仓被交易保护拦截：toast 为可读原因 + 恢复指引，不误报已提交", async () => {
    closeApi.create.mockRejectedValue(new CloseTaskError(409, "交易保护：已全部暂停，禁止新报单", "TRADE_GUARD_HALT_ALL"));
    const wrapper = mountGuardPanel([guardPosition("LONG", "2")]);

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    guardBodyButton("确认平仓").click();
    await flushPromises();
    await flushPromises();

    expect(closeApi.create).toHaveBeenCalledTimes(1);
    expect(messageMock.success).not.toHaveBeenCalled();
    expect(messageMock.error).toHaveBeenCalledWith(expect.stringContaining("rb2701 平仓失败"), expect.objectContaining({ duration: 5000 }));
    const text = String(messageMock.error.mock.calls[0]?.[0] ?? "");
    expect(text).toContain("交易保护：已全部暂停，禁止新报单");
    expect(text).toContain("恢复交易");
    wrapper.unmount();
  });
});
