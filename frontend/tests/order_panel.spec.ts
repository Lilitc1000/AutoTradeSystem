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

/** 快照时间贴近 now：展示层按 ts 降级，固定旧时间会被判过期。 */
const QUOTE: QuoteSnapshot = {
  symbol: "rb",
  contract: "rb2701",
  ts: new Date().toISOString(),
  last: "3081",
  pre_settlement: "3067",
  change_pct: 0.46,
  source: "ctp",
  quality: "executable",
  environment: "LIVE",
  depth_levels: 1,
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
    brokerOk?: boolean | null;
    brokerCheckedAt?: string | null;
    positionsError?: string | null;
    closeContracts?: string[];
    quote?: QuoteSnapshot | null;
    environment?: "LIVE" | "SIM" | null;
    accountId?: number | null;
  } = {},
): VueWrapper {
  return mount(OrderPanel, {
    attachTo: document.body,
    props: {
      contract: "rb2701",
      quote: options.quote === undefined ? QUOTE : options.quote,
      environment: options.environment ?? null,
      positions,
      accountId: options.accountId === undefined ? 1 : options.accountId,
      positionSource: options.positionSource ?? "BROKER",
      brokerOk: options.brokerOk ?? null,
      brokerCheckedAt: options.brokerCheckedAt ?? null,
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
  // 平仓确认主按钮为「确认平仓」，开仓仍为「确认提交」；按摘要里的动作选择。
  const summary = document.body.querySelector('[data-testid="order-confirm-summary"]')?.textContent ?? "";
  const isClose = summary.includes("平多") || summary.includes("平空");
  bodyButton(isClose ? "确认平仓" : "确认提交").click();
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

    await wrapper.get('[data-testid="order-close"]').trigger("click");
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

    await wrapper.get('[data-testid="order-close"]').trigger("click");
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

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(confirmModal(wrapper).props("show")).toBe(true);

    bodyButton("确认平仓").click();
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

    await wrapper.get('[data-testid="order-close"]').trigger("click");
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

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    bodyButton("确认平仓").click();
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

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    await confirmDialog();
    // 弹窗已关；立即再点同一方向平仓
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    await confirmDialog();

    expect(closeApi.create).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it("三键下单：操作区只有买开/卖开/平仓，旧平多/平空按钮不再存在", () => {
    const wrapper = mountPanel([position("LONG", "1")]);

    const labels = wrapper.findAll(".op-actions .op-btn").map((item) => item.text());
    expect(labels).toEqual(["买开", "卖开", "平仓"]);
    expect(wrapper.find('[data-testid="order-close-long"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="order-close-short"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("平仓提示不含内部字段，无仓/双边未选有可见灰字提示", () => {
    const long = mountPanel([position("LONG", "3")]);
    const title = long.get('[data-testid="order-close"]').attributes("title");
    expect(title).toBe("平多（卖出 1 手）");
    expect(title).not.toContain("direction");
    expect(long.find('[data-testid="order-close-hint"]').exists()).toBe(false);
    long.unmount();

    const none = mountPanel([]);
    expect(none.get('[data-testid="order-close-hint"]').text()).toBe("当前无可平持仓");
    none.unmount();

    const both = mountPanel([position("LONG", "2"), position("SHORT", "1")]);
    expect(both.get('[data-testid="order-close-hint"]').text()).toBe("请选择平仓方向");
    both.unmount();
  });

  it("只有多单时平仓自动定向为平多，不显示方向选择", () => {
    const wrapper = mountPanel([position("LONG", "1")]);

    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeUndefined();
    expect(close.attributes("title")).toContain("平多");
    expect(wrapper.find('[data-testid="order-close-direction"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("只有空单时平仓自动定向为平空，不显示方向选择", () => {
    const wrapper = mountPanel([position("SHORT", "1")]);

    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeUndefined();
    expect(close.attributes("title")).toContain("平空");
    expect(wrapper.find('[data-testid="order-close-direction"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("无持仓：平仓禁用并说明无仓/方向未知", () => {
    const wrapper = mountPanel([]);

    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeDefined();
    expect(close.attributes("title")).toContain("无可平持仓");
    expect(wrapper.find('[data-testid="order-close-direction"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("双边持仓：显示方向选择，未选时平仓禁用", () => {
    const wrapper = mountPanel([position("LONG", "2"), position("SHORT", "1")]);

    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeDefined();
    expect(close.attributes("title")).toContain("请先选择平多/平空");
    expect(wrapper.find('[data-testid="order-close-direction"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="order-close-direction-long"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="order-close-direction-short"]').exists()).toBe(true);
    wrapper.unmount();
  });

  it("双边持仓：选择平多后提交 CLOSE_LONG（direction=SHORT）", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t9", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2"), position("SHORT", "1")]);

    await wrapper.get('[data-testid="order-close-direction-long"]').trigger("click");
    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeUndefined();
    expect(close.attributes("title")).toContain("平多");
    await close.trigger("click");
    expect(bodyText()).toContain("平多确认");
    await confirmDialog();

    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ direction: "SHORT", offset: "CLOSE" }),
    );
    wrapper.unmount();
  });

  it("双边持仓：选择平空后提交 CLOSE_SHORT（direction=LONG）", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t10", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2"), position("SHORT", "1")]);

    await wrapper.get('[data-testid="order-close-direction-short"]').trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("平空确认");
    await confirmDialog();

    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ direction: "LONG", offset: "CLOSE" }),
    );
    wrapper.unmount();
  });

  it("确认框打开后切换方向选择不影响已冻结的平仓方向", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t11", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2"), position("SHORT", "1")]);

    await wrapper.get('[data-testid="order-close-direction-long"]').trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("平多确认");

    // 确认期间改选平空：pending 的 action/payload 已冻结，提交仍为平多
    await wrapper.get('[data-testid="order-close-direction-short"]').trigger("click");
    await confirmDialog();

    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ direction: "SHORT", offset: "CLOSE" }),
    );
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

  it("非 BROKER 且有持仓：仍按持仓方向提交，不由本地快照拦截", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t5", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "3")], { positionSource: "LOCAL" });

    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeUndefined();
    expect(close.attributes("title")).toContain("平多");
    await close.trigger("click");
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

  it("非 BROKER 且无持仓：无法解析方向，平仓禁用（不再猜测平多/平空）", () => {
    const wrapper = mountPanel([], { positionSource: "LOCAL" });

    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeDefined();
    expect(close.attributes("title")).toContain("无可平持仓");
    expect(closeApi.create).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("持仓接口失败但保留上次持仓：仍按上次方向可平仓", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t6", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("SHORT", "2")], {
      positionSource: "BROKER",
      positionsError: "持仓加载失败",
    });

    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeUndefined();
    await close.trigger("click");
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

  it("持仓接口失败且无持仓：平仓禁用并提示方向未知", () => {
    const wrapper = mountPanel([], {
      positionSource: "BROKER",
      positionsError: "持仓加载失败",
    });

    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeDefined();
    expect(close.attributes("title")).toContain("无可平持仓");
    wrapper.unmount();
  });

  it("非 BROKER 来源不按可平量截断数量", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t7", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "1")], { positionSource: "LOCAL" });

    const quick = wrapper.findAll(".op-qty button").find((item) => item.text() === "+5");
    expect(quick).toBeDefined();
    await quick!.trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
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
    await wrapper.get('[data-testid="order-close"]').trigger("click");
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

  it("BROKER 但对账不一致（brokerOk=false）不按可平量截断", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t8b", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "3")], { brokerOk: false });

    const quick = wrapper.findAll(".op-qty button").find((item) => item.text() === "+5");
    await quick!.trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("平多 6 手");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ direction: "SHORT", offset: "CLOSE", quantity: 6 }),
    );
    wrapper.unmount();
  });

  it("BROKER 快照陈旧时不按可平量截断（交后端兜底）", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t8c", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "3")], {
      brokerOk: true,
      brokerCheckedAt: new Date(Date.now() - 3_600_000).toISOString(),
    });

    const quick = wrapper.findAll(".op-qty button").find((item) => item.text() === "+5");
    await quick!.trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("平多 6 手");

    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ direction: "SHORT", offset: "CLOSE", quantity: 6 }),
    );
    wrapper.unmount();
  });

  it("202 受理后给 ≤3s 确认 toast：品种 + 已提交，不含任务信息", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t-ok", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    await confirmDialog();

    expect(messageMock.success).toHaveBeenCalledWith("rb2701 平仓已提交", { duration: 3000 });
    expect(bodyText()).not.toContain("t-ok");
    wrapper.unmount();
  });
});

describe("OrderPanel 数量快捷与确认框（S-03/S-04）", () => {
  it("首次进入默认市价；切换平多/平空沿用当前价型；无移动止损入口", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t9", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2"), position("SHORT", "2")]);

    const priceTypeButtons = wrapper.findAll(".op-pricetypes .op-pt");
    const activeLabel = priceTypeButtons.find((item) => item.classes().includes("active"))?.text();
    expect(activeLabel).toBe("市价");
    expect(bodyText()).not.toContain("移动止损");

    // 双边持仓：默认未选方向，平仓不可用
    expect(wrapper.get('[data-testid="order-close"]').attributes("disabled")).toBeDefined();

    // 默认市价：选平多后确认摘要与 payload 均为市价
    await wrapper.get('[data-testid="order-close-direction-long"]').trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("rb2701 平多 1 手 · 市价（按对手价追单）");
    expect(bodyText()).not.toContain("（市价）");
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
    await wrapper.get('[data-testid="order-close-direction-long"]').trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("平多 1 手 @ 3,080.00（对价）");
    bodyButton("取消").click();
    await flushPromises();

    await wrapper.get('[data-testid="order-close-direction-short"]').trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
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
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("平多 1 手");
    wrapper.unmount();
  });

  it("失败只 toast：品种 + 剩余手数，不展示 API 原文、不重开弹窗", async () => {
    closeApi.create.mockRejectedValue(
      new CloseTaskError(400, "可平量不足", "CLOSE_INSUFFICIENT", "0", "rb2701"),
    );
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    await confirmDialog();

    expect(confirmModal(wrapper).props("show")).toBe(false);
    expect(messageMock.error).toHaveBeenCalledWith(
      "rb2701 平仓失败，剩余 0 手；请重试或到总览处理挂单",
      { duration: 5000 },
    );
    expect(bodyText()).not.toContain("API /api/trading/close-tasks");
    wrapper.unmount();
  });

  it("处理中（重复提交）只提示“平仓处理中”", async () => {
    closeApi.create.mockRejectedValue(
      new CloseTaskError(409, "平仓处理中", "CLOSE_TASK_ACTIVE", null, "rb2701"),
    );
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    await confirmDialog();

    expect(messageMock.warning).toHaveBeenCalledWith("rb2701 平仓处理中", { duration: 5000 });
    wrapper.unmount();
  });

  it("开仓路径仍为同步确认框（不受平仓异步改造影响）", async () => {
    closeApi.create.mockResolvedValue({ task_id: "unused", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("平多确认");
    bodyButton("取消").click();
    await flushPromises();

    // 买开按钮仍打开确认框（开仓提交路径未改；本用例只验证入口与文案）
    const buy = wrapper.findAll(".op-btn").find((item) => item.text() === "买开");
    await buy!.trigger("click");
    expect(bodyText()).toContain("买开确认");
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

    await wrapper.get('[data-testid="order-close"]').trigger("click");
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

    await wrapper.get('[data-testid="order-close"]').trigger("click");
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

    const buy = wrapper.findAll(".op-btn").find((item) => item.text() === "买开");
    await buy!.trigger("click");
    expect(bodyText()).toContain("rb2701 买开");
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
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("rb2701 平多");
    bodyButton("取消").click();
    await flushPromises();

    const select = wrapper.findComponent(NSelect);
    expect(select.exists()).toBe(true);
    select.vm.$emit("update:value", "rb2610");
    await flushPromises();

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("rb2610 平多");
    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ contract: "rb2610", direction: "SHORT", offset: "CLOSE" }),
    );
    wrapper.unmount();
  });

  it("切换平仓合约重算方向：不同合约分别自动定向", async () => {
    closeApi.create.mockResolvedValue({ task_id: "c5", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel(
      [position("LONG", "2", "rb2610"), position("SHORT", "1", "rb2701")],
      { closeContracts: ["rb2610", "rb2701"] },
    );

    // 默认 rb2610（只有多单）：平仓自动定向为平多
    const close = wrapper.get('[data-testid="order-close"]');
    expect(close.attributes("disabled")).toBeUndefined();
    expect(close.attributes("title")).toContain("平多");
    expect(wrapper.find('[data-testid="order-close-direction"]').exists()).toBe(false);

    wrapper.findComponent(NSelect).vm.$emit("update:value", "rb2701");
    await flushPromises();

    // 切到 rb2701（只有空单）：方向重算为平空
    expect(close.attributes("title")).toContain("平空");
    await close.trigger("click");
    expect(bodyText()).toContain("rb2701 平空");
    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ contract: "rb2701", direction: "LONG", offset: "CLOSE" }),
    );
    wrapper.unmount();
  });

  it("切换平仓合约会清空已选的平仓方向（双边 → 单边/另一边）", async () => {
    const wrapper = mountPanel(
      [
        position("LONG", "2", "rb2610"),
        position("SHORT", "1", "rb2610"),
        position("SHORT", "2", "rb2701"),
      ],
      { closeContracts: ["rb2610", "rb2701"] },
    );

    // rb2610 双边：选平多后可用
    expect(wrapper.get('[data-testid="order-close"]').attributes("disabled")).toBeDefined();
    await wrapper.get('[data-testid="order-close-direction-long"]').trigger("click");
    expect(wrapper.get('[data-testid="order-close"]').attributes("disabled")).toBeUndefined();

    wrapper.findComponent(NSelect).vm.$emit("update:value", "rb2701");
    await flushPromises();

    // rb2701 单边空：自动平空，不受上一个合约的选择影响
    expect(wrapper.get('[data-testid="order-close"]').attributes("title")).toContain("平空");
    expect(wrapper.find('[data-testid="order-close-direction"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("确认框打开后持仓刷新/行情换月不会改变已确认的平仓合约", async () => {
    closeApi.create.mockResolvedValue({ task_id: "c4", contract: "rb2610", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2", "rb2610")], {
      closeContracts: ["rb2610"],
    });

    await wrapper.get('[data-testid="order-close"]').trigger("click");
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

describe("OrderPanel 实盘行情门", () => {
  const UNAVAILABLE: QuoteSnapshot = {
    ...QUOTE,
    last: null,
    quality: "unavailable",
    quote_unavailable_reason: "CTP_NO_TICK",
    bids: [],
    asks: [],
    depth_levels: 0,
  };

  it("LIVE 行情不可执行：开仓按钮禁用 + 面板提示原因", () => {
    const wrapper = mountPanel([position("LONG", "2")], { quote: UNAVAILABLE });

    expect(wrapper.get('[data-testid="order-open-long"]').attributes("disabled")).toBeDefined();
    expect(wrapper.get('[data-testid="order-open-short"]').attributes("disabled")).toBeDefined();
    expect(wrapper.get('[data-testid="order-open-long"]').attributes("title")).toContain(
      "实盘开仓/保护单已阻断（保证金风控）",
    );
    const alert = wrapper.get('[data-testid="order-quote-blocked"]');
    expect(alert.text()).toContain("CTP 无行情推送");
    expect(alert.text()).toContain("平仓需实时柜台校验");
    // 价格不可展示，但必须说明而不是显示旧价
    expect(wrapper.text()).toContain("无实时行情");
    wrapper.unmount();
  });

  it("LIVE 行情不可执行：平仓入口保留（可用性由后端柜台校验兜底）", async () => {
    closeApi.create.mockResolvedValue({ task_id: "q1", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2")], { quote: UNAVAILABLE });

    const closeLong = wrapper.get('[data-testid="order-close"]');
    expect(closeLong.attributes("disabled")).toBeUndefined();
    expect(closeLong.attributes("title")).toContain("实时柜台校验");

    await closeLong.trigger("click");
    expect(bodyText()).toContain("平多确认");
    await confirmDialog();
    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ direction: "SHORT", offset: "CLOSE", price_type: "MARKET" }),
    );
    wrapper.unmount();
  });

  it("确认框打开后行情转为不可执行：回车/确认提交仍被复核拦截", async () => {
    manualOrderApi.placeManualOrder.mockResolvedValue({});
    const wrapper = mountPanel([], { quote: QUOTE });

    const buy = wrapper.findAll(".op-btn").find((item) => item.text() === "买开");
    await buy!.trigger("click");
    expect(bodyText()).toContain("买开确认");

    // 确认期间行情更新为不可执行（轮询/SSE），确认框内提交必须 fail-closed
    await wrapper.setProps({ quote: UNAVAILABLE });
    await flushPromises();
    bodyButton("确认提交").click();
    await flushPromises();

    expect(manualOrderApi.placeManualOrder).not.toHaveBeenCalled();
    // 弹窗已被 positive-click 关闭；原因必须留在面板错误区，不能静默丢弃
    expect(wrapper.get('[data-testid="order-error"]').text()).toContain("CTP 无行情推送");
    wrapper.unmount();
  });

  it("SIM 环境行情不可用不禁用前端入口（展示不可用，后端 fail-closed）", () => {
    const wrapper = mountPanel([position("LONG", "1")], {
      quote: { ...UNAVAILABLE, environment: "SIM", quality: "unavailable" },
      environment: "SIM",
    });
    expect(wrapper.get('[data-testid="order-open-long"]').attributes("disabled")).toBeUndefined();
    expect(wrapper.find('[data-testid="order-quote-blocked"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("environment 缺失时用账号环境兜底判定 LIVE", () => {
    const wrapper = mountPanel([position("LONG", "1")], {
      quote: { ...UNAVAILABLE, environment: null },
      environment: "LIVE",
    });
    expect(wrapper.get('[data-testid="order-open-long"]').attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });
});

describe("OrderPanel 显式交易账号", () => {
  it("开仓提交必须携带当前激活 account_id", async () => {
    manualOrderApi.placeManualOrder.mockResolvedValue({ plans: [] });
    const wrapper = mountPanel([position("LONG", "2")], { accountId: 42 });

    const buy = wrapper.findAll(".op-btn").find((item) => item.text() === "买开");
    await buy!.trigger("click");
    expect(bodyText()).toContain("买开确认");
    await confirmDialog();

    expect(manualOrderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({ account_id: 42, contract: "rb2701" }),
    );
    wrapper.unmount();
  });

  it("平仓提交必须携带当前激活 account_id", async () => {
    closeApi.create.mockResolvedValue({ task_id: "t-acc", contract: "rb2701", status: "PENDING" });
    const wrapper = mountPanel([position("LONG", "2")], { accountId: 7 });

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    await confirmDialog();

    expect(closeApi.create).toHaveBeenCalledWith(
      expect.objectContaining({ account_id: 7, contract: "rb2701" }),
    );
    wrapper.unmount();
  });

  it("无账号：提示并禁用全部下单入口，不发起任何请求", async () => {
    const wrapper = mountPanel([], { accountId: null, positionSource: "LOCAL" });

    expect(wrapper.get('[data-testid="order-no-account"]').text()).toContain("未激活交易账号");
    expect(wrapper.get('[data-testid="order-no-account"]').text()).toContain("前往交易账号页");
    for (const id of ["order-open-long", "order-open-short", "order-close"]) {
      expect(wrapper.get(`[data-testid="${id}"]`).attributes("disabled")).toBeDefined();
    }

    await wrapper.get('[data-testid="order-open-long"]').trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    await flushPromises();

    expect(manualOrderApi.placeManualOrder).not.toHaveBeenCalled();
    expect(closeApi.create).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});

describe("OrderPanel 确认框摘要与 payload 一致（F-109）", () => {
  it("确认框打开后行情变化，摘要与最终 payload 仍保持一致", async () => {
    manualOrderApi.placeManualOrder.mockResolvedValue({ plans: [] });
    const wrapper = mountPanel([position("LONG", "2")]);

    const opponent = wrapper.findAll(".op-pt").find((item) => item.text() === "对价");
    await opponent!.trigger("click");
    const buy = wrapper.findAll(".op-btn").find((item) => item.text() === "买开");
    await buy!.trigger("click");
    expect(bodyText()).toContain("买开 1 手 @ 3,081.00（对价）");

    // 确认框打开后行情跳到 3100；提交必须仍使用摘要里的 3081，不得摘要落后 payload。
    await wrapper.setProps({ quote: { ...QUOTE, ask1: "3100", asks: [["3100", "10"]] } });
    await confirmDialog();

    expect(manualOrderApi.placeManualOrder).toHaveBeenCalledWith(
      expect.objectContaining({ price_type: "LIMIT", limit_price: "3081" }),
    );
    wrapper.unmount();
  });

  it("确认期间可平量降为 0：不静默关闭，弹窗内可见提示且不提交", async () => {
    const wrapper = mountPanel([position("LONG", "2")]);

    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(confirmModal(wrapper).props("show")).toBe(true);

    // 持仓刷新后柜台可平量归零
    await wrapper.setProps({ positions: [] });
    await confirmDialog();

    expect(confirmModal(wrapper).props("show")).toBe(true);
    expect(bodyText()).toContain("当前方向已无可平持仓");
    expect(closeApi.create).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("确认期间可平量低于已确认数量：提示重新选择，不静默改量提交", async () => {
    const wrapper = mountPanel([position("LONG", "3")]);

    const quick = wrapper.findAll(".op-qty button").find((item) => item.text() === "+5");
    await quick!.trigger("click");
    await wrapper.get('[data-testid="order-close"]').trigger("click");
    expect(bodyText()).toContain("平多 3 手");

    await wrapper.setProps({ positions: [position("LONG", "2")] });
    await confirmDialog();

    expect(confirmModal(wrapper).props("show")).toBe(true);
    expect(bodyText()).toContain("可平持仓已降至 2 手");
    expect(closeApi.create).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});
