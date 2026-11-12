/** 下单面板组件测试（F-01/F-03/F-10）：平多/平空两条路径、可平量禁用、数量边界、
 *  平仓按实际持仓合约提交（行情主力换月不得覆盖）。 */

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { NSelect } from "naive-ui";
import { afterEach, describe, expect, it, vi } from "vitest";
import OrderPanel from "../src/components/OrderPanel.vue";
import OrderConfirmModal from "../src/components/OrderConfirmModal.vue";
import { CloseTaskError } from "../src/api/manual_close";
import type { QuoteSnapshot } from "../src/api/market";
import type { Position } from "../src/api/types";

const closeApi = vi.hoisted(() => ({ create: vi.fn(), get: vi.fn() }));
const manualOrderApi = vi.hoisted(() => ({ placeManualOrder: vi.fn() }));
const messageMock = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
}));
const requestIdMock = vi.hoisted(() => ({
  next: vi.fn<() => string>(() => "cid-default"),
}));

vi.mock("../src/api/manual_close", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/manual_close")>();
  return { ...actual, closeTaskApi: closeApi };
});

vi.mock("../src/api/manual_order", () => ({
  placeManualOrder: manualOrderApi.placeManualOrder,
}));

vi.mock("../src/lib/manual_close", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/lib/manual_close")>();
  return { ...actual, newClientRequestId: () => requestIdMock.next() };
});

vi.mock("naive-ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("naive-ui")>();
  return { ...actual, useMessage: () => messageMock };
});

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

function position(
  direction: "LONG" | "SHORT",
  quantity: string,
  contract = "rb2701",
): Position {
  return {
    id: 1,
    instance_id: "broker",
    contract,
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
  options: {
    positionSource?: "LOCAL" | "BROKER";
    positionsError?: string | null;
    closeContracts?: string[];
  } = {},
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
      closeContracts: options.closeContracts ?? [],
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

function confirmModal(wrapper: VueWrapper) {
  return wrapper.findComponent(OrderConfirmModal);
}

async function confirmDialog(): Promise<void> {
  bodyButton("确认提交").click();
  await flushPromises();
}

afterEach(() => {
  vi.useRealTimers();
  document.body.innerHTML = "";
  closeApi.create.mockReset();
  closeApi.get.mockReset();
  manualOrderApi.placeManualOrder.mockReset();
  messageMock.success.mockReset();
  messageMock.error.mockReset();
  messageMock.warning.mockReset();
  messageMock.info.mockReset();
  requestIdMock.next.mockReset();
  requestIdMock.next.mockReturnValue("cid-default");
});

describe("OrderPanel 平仓方向（F-01/F-10）", () => {
  it("平多：确认文案标明平多，提交 direction=SHORT, offset=CLOSE", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t1", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "3")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多确认");
    expect(bodyText()).toContain("平多 1 手");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({
        contract: "rb2701",
        direction: "SHORT",
        offset: "CLOSE",
        quantity: 1,
        client_request_id: expect.any(String),
      }),
    );
    wrapper.unmount();
  });

  it("平空：确认文案标明平空，提交 direction=LONG, offset=CLOSE", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t2", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("SHORT", "2")]);

    await wrapper.get('[data-testid="order-close-short"]').trigger("click");
    expect(bodyText()).toContain("平空确认");
    expect(bodyText()).toContain("平空 1 手");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({
        contract: "rb2701",
        direction: "LONG",
        offset: "CLOSE",
        quantity: 1,
      }),
    );
    wrapper.unmount();
  });

  it("确认后弹窗立即关闭，不等待 HTTP、不显示 loading/平仓中文案", async () => {
    let resolveCreate!: (value: unknown) => void;
    closeApi.create.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveCreate = resolve;
        }),
    );
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(confirmModal(wrapper).props("show")).toBe(true);

    bodyButton("确认提交").click();
    await flushPromises();

    // 未等后端返回就已关闭，且页面无任务态/可平量文案
    expect(confirmModal(wrapper).props("show")).toBe(false);
    expect(closeApi.create).toHaveBeenCalledTimes(1);
    expect(bodyText()).not.toContain("提交中");
    expect(bodyText()).not.toContain("平仓中");
    expect(bodyText()).not.toContain("可平量");
    expect(bodyText()).not.toContain("任务");

    resolveCreate({ task_id: "t3", contract: "rb2701", status: "PENDING" });
    await flushPromises();
    expect(wrapper.emitted("close-submitted")).toHaveLength(1);
    wrapper.unmount();
  });

  it("client_request_id 在打开确认框时生成，提交时原样携带", async () => {
    requestIdMock.next.mockReturnValue("cid-open");
    closeApi.create.mockResolvedValue({ task_id: "t-id", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    // 打开确认框即生成一次幂等键
    expect(requestIdMock.next).toHaveBeenCalledTimes(1);

    // 提交阶段若重新生成会得到不同值：用它暴露“每次提交新生成”的回归
    requestIdMock.next.mockReturnValue("cid-submit");
    await confirmDialog();

    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ client_request_id: "cid-open" }),
    );
    wrapper.unmount();
  });

  it("卸载后在途 create 返回不再启动终态轮询/不弹旧账号 toast", async () => {
    vi.useFakeTimers();
    let resolveCreate!: (value: unknown) => void;
    closeApi.create.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveCreate = resolve;
        }),
    );
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    bodyButton("确认提交").click();
    await vi.advanceTimersByTimeAsync(0);
    expect(closeApi.create).toHaveBeenCalledTimes(1);

    // 组件卸载（如切账号触发导航/关闭）后才收到 202
    wrapper.unmount();
    resolveCreate({ task_id: "t-late", contract: "rb2701", status: "PENDING" });
    await vi.advanceTimersByTimeAsync(60_000);

    expect(closeApi.get).not.toHaveBeenCalled();
    expect(messageMock.error).not.toHaveBeenCalled();
  });

  it("1s 内重复平仓只发一次请求（体验层去抖）", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t4", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    await confirmDialog();
    // 弹窗已关；立即再点同一方向平仓
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    await confirmDialog();

    expect(closeApi.create).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it("BROKER 可平量为 0 的路径禁用：只有多单时平空禁用", async () => {
    const wrapper = mountPanel([position("LONG", "1")]);

    expect(wrapper.get('[data-testid="order-close-long"]').attributes("disabled")).toBeUndefined();
    expect(wrapper.get('[data-testid="order-close-short"]').attributes("disabled")).toBeDefined();
    expect(wrapper.get('[data-testid="order-close-short"]').attributes("title")).toContain(
      "无可平持仓",
    );
    wrapper.unmount();
  });

  it("BROKER 可平量为 0 的路径禁用：只有空单时平多禁用", async () => {
    const wrapper = mountPanel([position("SHORT", "1")]);

    expect(wrapper.get('[data-testid="order-close-long"]').attributes("disabled")).toBeDefined();
    expect(wrapper.get('[data-testid="order-close-short"]').attributes("disabled")).toBeUndefined();
    wrapper.unmount();
  });

  it("面板不再展示可平量数字，只保留持仓来源", async () => {
    const wrapper = mountPanel([position("LONG", "3")]);

    const source = wrapper.get('[data-testid="order-position-source"]');
    expect(source.text()).toContain("CTP 柜台");
    expect(source.text()).not.toContain("可平");
    expect(bodyText()).not.toContain("可平");
    wrapper.unmount();
  });

  it("非 BROKER 可平量为 0 时仍可提交，由后端 409 兜底", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t5", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([], { positionSource: "LOCAL" });

    const closeLong = wrapper.get('[data-testid="order-close-long"]');
    expect(closeLong.attributes("disabled")).toBeUndefined();
    await closeLong.trigger("click");
    expect(bodyText()).toContain("平多确认");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({
        direction: "SHORT",
        offset: "CLOSE",
        quantity: 1,
      }),
    );
    wrapper.unmount();
  });

  it("持仓接口失败时不按可平量拦截平仓", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t6", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([], {
      positionSource: "BROKER",
      positionsError: "持仓加载失败",
    });

    const closeShort = wrapper.get('[data-testid="order-close-short"]');
    expect(closeShort.attributes("disabled")).toBeUndefined();
    await closeShort.trigger("click");
    expect(bodyText()).toContain("平空确认");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({
        direction: "LONG",
        offset: "CLOSE",
        quantity: 1,
      }),
    );
    wrapper.unmount();
  });

  it("非 BROKER 来源不按可平量截断数量", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t7", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "1")], { positionSource: "LOCAL" });

    const quick = wrapper.findAll(".op-qty button").find((item) => item.text() === "+5");
    expect(quick).toBeDefined();
    await quick!.trigger("click");
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多 6 手");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({
        direction: "SHORT",
        offset: "CLOSE",
        quantity: 6,
      }),
    );
    wrapper.unmount();
  });

  it("BROKER 来源超量时按对应方向可平量截断", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t8", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "3")]);

    const quick = wrapper.findAll(".op-qty button").find((item) => item.text() === "+5");
    expect(quick).toBeDefined();
    await quick!.trigger("click");
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多 3 手");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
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
    closeApi.create.mockResolvedValue({ task_id: "t9", contract: "rb2701", status: "PENDING" });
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
    expect(closeApi.create).toHaveBeenLastCalledWith(
      expect.objectContaining({
        direction: "SHORT",
        offset: "CLOSE",
        price_type: "MARKET",
      }),
    );
    const marketCall = closeApi.create.mock.calls[closeApi.create.mock.calls.length - 1];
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
    expect(closeApi.create).toHaveBeenLastCalledWith(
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

  it("失败只 toast：品种 + 剩余手数，不展示 API 原文、不重开弹窗", async () => {
    closeApi.create.mockRejectedValue(
      new CloseTaskError(400, "可平量不足", "CLOSE_INSUFFICIENT", "0", "rb2701"),
    );
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    await confirmDialog();

    expect(confirmModal(wrapper).props("show")).toBe(false);
    expect(messageMock.error).toHaveBeenCalledWith("rb2701 平仓失败，剩余 0 手", {
      duration: 5000,
    });
    expect(bodyText()).not.toContain("API /api/trading/close-tasks");
    wrapper.unmount();
  });

  it("处理中（重复提交）只提示“平仓处理中”", async () => {
    closeApi.create.mockRejectedValue(
      new CloseTaskError(409, "平仓处理中", "CLOSE_TASK_ACTIVE", null, "rb2701"),
    );
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    await confirmDialog();

    expect(messageMock.warning).toHaveBeenCalledWith("rb2701 平仓处理中", { duration: 5000 });
    wrapper.unmount();
  });

  it("开仓路径仍为同步确认框（不受平仓异步改造影响）", async () => {
    closeApi.create.mockResolvedValue({ task_id: "unused", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("平多确认");
    bodyButton("取消").click();
    await flushPromises();

    // 买多按钮仍打开确认框（开仓提交路径未改；本用例只验证入口与文案）
    const buy = wrapper.findAll(".op-btn").find((item) => item.text() === "买多");
    await buy!.trigger("click");
    expect(bodyText()).toContain("买多确认");
    expect(closeApi.create).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});

describe("OrderPanel 平仓合约（F-03）", () => {
  it("行情主力与持仓合约不一致时，平多提交到持仓合约而不是行情合约", async () => {
    closeApi.create.mockResolvedValue({ task_id: "c1", contract: "rb2610", status: "PENDING" });
    // 行情 contract=rb2701（mountPanel 默认），当前品种实际持仓在 rb2610
    const wrapper = mountPanel([position("LONG", "2", "rb2610")], {
      closeContracts: ["rb2610"],
    });

    expect(wrapper.find('[data-testid="order-close-contract"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="order-close-contract"]').text()).toContain("rb2610");

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("rb2610 平多");
    expect(bodyText()).not.toContain("rb2701 平多");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({
        contract: "rb2610",
        direction: "SHORT",
        offset: "CLOSE",
        quantity: 1,
      }),
    );
    wrapper.unmount();
  });

  it("平空同样提交到持仓合约", async () => {
    closeApi.create.mockResolvedValue({ task_id: "c2", contract: "rb2610", status: "PENDING" });
    const wrapper = mountPanel([position("SHORT", "2", "rb2610")], {
      closeContracts: ["rb2610"],
    });

    await wrapper.get('[data-testid="order-close-short"]').trigger("click");
    expect(bodyText()).toContain("rb2610 平空");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({
        contract: "rb2610",
        direction: "LONG",
        offset: "CLOSE",
      }),
    );
    wrapper.unmount();
  });

  it("开仓仍按行情/当前合约提交，不受持仓合约影响", async () => {
    manualOrderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([position("LONG", "2", "rb2610")], {
      closeContracts: ["rb2610"],
    });

    const buy = wrapper.findAll(".op-btn").find((item) => item.text() === "买多");
    await buy!.trigger("click");
    expect(bodyText()).toContain("rb2701 买多");
    bodyButton("确认提交").click();
    await flushPromises();

    expect(manualOrderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        contract: "rb2701",
        direction: "LONG",
        offset: "OPEN",
      }),
    );
    wrapper.unmount();
  });

  it("多合约持仓时默认按持仓量最大合约，可切换后提交对应合约", async () => {
    closeApi.create.mockResolvedValue({ task_id: "c3", contract: "rb2610", status: "PENDING" });
    const wrapper = mountPanel(
      [position("LONG", "5", "rb2701"), position("LONG", "2", "rb2610")],
      { closeContracts: ["rb2701", "rb2610"] },
    );

    // 默认取池首（持仓量最大）
    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("rb2701 平多");
    bodyButton("取消").click();
    await flushPromises();

    const select = wrapper.findComponent(NSelect);
    expect(select.exists()).toBe(true);
    select.vm.$emit("update:value", "rb2610");
    await flushPromises();

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(bodyText()).toContain("rb2610 平多");
    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ contract: "rb2610", direction: "SHORT", offset: "CLOSE" }),
    );
    wrapper.unmount();
  });

  it("按选中持仓合约计算可平量：选中合约无该方向持仓时按钮禁用", async () => {
    const wrapper = mountPanel(
      [position("LONG", "2", "rb2610"), position("SHORT", "1", "rb2701")],
      { closeContracts: ["rb2610", "rb2701"] },
    );

    // 默认 rb2610（只有多单）：平多可用，平空禁用
    expect(wrapper.get('[data-testid="order-close-long"]').attributes("disabled")).toBeUndefined();
    expect(wrapper.get('[data-testid="order-close-short"]').attributes("disabled")).toBeDefined();

    wrapper.findComponent(NSelect).vm.$emit("update:value", "rb2701");
    await flushPromises();

    // 切到 rb2701（只有空单）：平空可用，平多禁用
    expect(wrapper.get('[data-testid="order-close-long"]').attributes("disabled")).toBeDefined();
    expect(wrapper.get('[data-testid="order-close-short"]').attributes("disabled")).toBeUndefined();
    wrapper.unmount();
  });

  it("确认框打开后持仓刷新/行情换月不会改变已确认的平仓合约", async () => {
    closeApi.create.mockResolvedValue({ task_id: "c4", contract: "rb2610", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2", "rb2610")], {
      closeContracts: ["rb2610"],
    });

    await wrapper.get('[data-testid="order-close-long"]').trigger("click");
    expect(confirmModal(wrapper).props("show")).toBe(true);

    // 确认期间持仓刷新为另一个合约、行情主力也变化
    await wrapper.setProps({ closeContracts: ["rb2701"] });
    await flushPromises();

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ contract: "rb2610" }),
    );
    wrapper.unmount();
  });
});
