/** 下单面板组件测试（F-01）：平多/平空两条路径、可平量禁用、数量边界。
 *  只 mock 下单 API，断言真实提交 payload，不依赖柜台。 */

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import OrderPanel from "../src/components/OrderPanel.vue";
import type { QuoteSnapshot } from "../src/api/market";
import type { Position } from "../src/api/types";

const orderApi = vi.hoisted(() => ({ placeManualOrder: vi.fn() }));

vi.mock("../src/api/manual_order", () => ({
  placeManualOrder: orderApi.placeManualOrder,
}));

const QUOTE: QuoteSnapshot = {
  symbol: "rb",
  ts: "2026-11-07T09:00:00",
  last: "3081",
  prev_close: "3067",
  change_pct: 0.46,
  bid1: "3080",
  ask1: "3081",
  bids: [["3080", "50"]],
  asks: [["3081", "20"]],
  live: true,
};

function position(direction: "LONG" | "SHORT", quantity: string): Position {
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

function mountPanel(
  positions: Position[],
  options: { positionSource?: "LOCAL" | "BROKER"; positionsError?: string | null } = {},
): VueWrapper {
  return mount(OrderPanel, {
    attachTo: document.body,
    props: {
      contract: "rb2701",
      quote: QUOTE,
      positions,
      accountActive: true,
      positionSource: options.positionSource ?? "BROKER",
      positionsError: options.positionsError ?? null,
    },
  });
}

function bodyButton(text: string): HTMLButtonElement {
  const button = Array.from(document.body.querySelectorAll("button")).find(
    (item) => item.textContent?.trim() === text,
  );
  if (!button) throw new Error(`未找到按钮：${text}`);
  return button;
}

function bodyText(): string {
  return document.body.textContent ?? "";
}

async function confirmDialog(): Promise<void> {
  bodyButton("确认提交").click();
  await flushPromises();
}

afterEach(() => {
  document.body.innerHTML = "";
  orderApi.placeManualOrder.mockReset();
});

describe("OrderPanel 平仓方向（F-01）", () => {
  it("平多：确认文案标明平多，提交 direction=SHORT, offset=CLOSE", async () => {
    orderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([position("LONG", "3")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多确认");
    expect(bodyText()).toContain("平多 1 手");

    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        contract: "rb2701",
        direction: "SHORT",
        offset: "CLOSE",
        quantity: 1,
      }),
    );
    wrapper.unmount();
  });

  it("平空：确认文案标明平空，提交 direction=LONG, offset=CLOSE", async () => {
    orderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([position("SHORT", "2")]);

    await wrapper.get('[data-testid="order-close-short"]').trigger("click");
    expect(bodyText()).toContain("平空确认");
    expect(bodyText()).toContain("平空 1 手");

    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        contract: "rb2701",
        direction: "LONG",
        offset: "CLOSE",
        quantity: 1,
      }),
    );
    wrapper.unmount();
  });

  it("BROKER 可平量为 0 的路径禁用：只有多单时平空禁用", async () => {
    const wrapper = mountPanel([position("LONG", "1")]);

    expect(wrapper.get('[data-testid="order-close-long"]').attributes("disabled")).toBeUndefined();
    expect(wrapper.get('[data-testid="order-close-short"]').attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });

  it("BROKER 可平量为 0 的路径禁用：只有空单时平多禁用", async () => {
    const wrapper = mountPanel([position("SHORT", "1")]);

    expect(wrapper.get('[data-testid="order-close-long"]').attributes("disabled")).toBeDefined();
    expect(wrapper.get('[data-testid="order-close-short"]').attributes("disabled")).toBeUndefined();
    wrapper.unmount();
  });

  it("非 BROKER 可平量为 0 时仍可提交，由后端 409 兜底", async () => {
    orderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([], { positionSource: "LOCAL" });

    const closeLong = wrapper.get('[data-testid="order-close-long"]');
    expect(closeLong.attributes("disabled")).toBeUndefined();
    await closeLong.trigger("click");
    expect(bodyText()).toContain("平多确认");

    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        direction: "SHORT",
        offset: "CLOSE",
        quantity: 1,
      }),
    );
    wrapper.unmount();
  });

  it("持仓接口失败时不按可平量拦截平仓", async () => {
    orderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([], {
      positionSource: "BROKER",
      positionsError: "持仓加载失败",
    });

    const closeShort = wrapper.get('[data-testid="order-close-short"]');
    expect(closeShort.attributes("disabled")).toBeUndefined();
    await closeShort.trigger("click");
    expect(bodyText()).toContain("平空确认");

    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        direction: "LONG",
        offset: "CLOSE",
        quantity: 1,
      }),
    );
    wrapper.unmount();
  });

  it("非 BROKER 来源不按可平量截断数量", async () => {
    orderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([position("LONG", "1")], { positionSource: "LOCAL" });

    const quick = wrapper.findAll(".op-qty button").find((item) => item.text() === "+5");
    expect(quick).toBeDefined();
    await quick!.trigger("click");
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多 6 手");

    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        direction: "SHORT",
        offset: "CLOSE",
        quantity: 6,
      }),
    );
    wrapper.unmount();
  });

  it("BROKER 来源超量时按对应方向可平量截断", async () => {
    orderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([position("LONG", "3")]);

    const quick = wrapper.findAll(".op-qty button").find((item) => item.text() === "+5");
    expect(quick).toBeDefined();
    await quick!.trigger("click");
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多 3 手");

    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        direction: "SHORT",
        offset: "CLOSE",
        quantity: 3,
      }),
    );
    wrapper.unmount();
  });
});

describe("OrderPanel 数量快捷与确认框（S-03/S-04）", () => {
  it("首次进入默认市价；切换平多/平空沿用当前价型；无移动止损入口", async () => {
    orderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([position("LONG", "2"), position("SHORT", "2")]);

    const priceTypeButtons = wrapper.findAll(".op-pt");
    const activeLabel = priceTypeButtons.find((item) => item.classes().includes("active"))?.text();
    expect(activeLabel).toBe("市价");
    expect(bodyText()).not.toContain("移动止损");

    // 默认市价：平多确认摘要与 payload 均为市价
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多 1 手");
    expect(bodyText()).toContain("市价（对手价追单）");
    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenLastCalledWith(
      expect.objectContaining({
        direction: "SHORT",
        offset: "CLOSE",
        price_type: "MARKET",
      }),
    );
    const marketCall = orderApi.placeManualOrder.mock.calls[orderApi.placeManualOrder.mock.calls.length - 1];
    const marketPayload = marketCall?.[0] as Record<string, unknown>;
    expect(marketPayload).not.toHaveProperty("trailing_mode");
    expect(marketPayload).not.toHaveProperty("trail_distance");

    // 手动切到对价后，平多 → 取消 → 平空仍沿用对价
    const opponent = priceTypeButtons.find((item) => item.text() === "对价");
    await opponent!.trigger("click");
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多 1 手 @ 3,080.00（对价）");
    bodyButton("取消").click();
    await flushPromises();

    await wrapper.get('[data-testid="order-close-short"]').trigger("click");
    expect(bodyText()).toContain("平空 1 手 @ 3,081.00（对价）");
    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenLastCalledWith(
      expect.objectContaining({
        direction: "LONG",
        offset: "CLOSE",
        price_type: "LIMIT",
        limit_price: "3081",
      }),
    );
    wrapper.unmount();
  });

  it("数量快捷为 −10/−5/+5/+10，且不会低于 1", async () => {
    const wrapper = mountPanel([position("LONG", "30")]);
    // 过滤 n-input-number 内部无文本的步进按钮
    const buttons = wrapper
      .findAll(".op-qty button")
      .filter((item) => item.text().length > 0);
    expect(buttons.map((item) => item.text())).toEqual(["−10", "−5", "+5", "+10"]);
    // 初始 1 手：减号不可用
    expect(buttons[0].attributes("disabled")).toBeDefined();
    expect(buttons[1].attributes("disabled")).toBeDefined();
    await buttons[2].trigger("click"); // +5 → 6
    await buttons[0].trigger("click"); // −10 → 1（钳制）
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多 1 手");
    wrapper.unmount();
  });

  it("提交失败：错误显示在确认框内、不展示 API 原文、弹窗保持打开", async () => {
    orderApi.placeManualOrder.mockRejectedValue(
      new Error("API /api/trading/orders -> 409: 可平量不足（柜台可平 0 手）"),
    );
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    await confirmDialog();

    expect(bodyText()).toContain("平多确认");
    expect(bodyText()).toContain("可平量不足");
    expect(bodyText()).toContain("请刷新持仓");
    expect(bodyText()).not.toContain("API /api/trading/orders");
    wrapper.unmount();
  });

  it("提交中禁止关闭与重复提交", async () => {
    let resolveOrder!: (value: unknown) => void;
    orderApi.placeManualOrder.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveOrder = resolve;
        }),
    );
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    await confirmDialog();
    expect(orderApi.placeManualOrder).toHaveBeenCalledTimes(1);

    // 提交中再点确认：不得重复发请求；取消按钮禁用
    bodyButton("确认提交").click();
    await flushPromises();
    expect(orderApi.placeManualOrder).toHaveBeenCalledTimes(1);
    expect(bodyButton("取消").disabled).toBe(true);

    resolveOrder({});
    await flushPromises();
    wrapper.unmount();
  });
});
