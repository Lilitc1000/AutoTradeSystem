/** R-26 保护单行详情：
 *  - 只读详情弹窗字段完整，缺失统一「未知」，不伪造 0；
 *  - 策略维护单 / owner 只读作用域都允许打开详情，详情内无写操作；
 *  - 列表行操作始终渲染「详情」入口。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ProtectiveOrderView } from "../src/api/protective_orders";
import ProtectiveOrderDetailModal from "../src/features/protection/ProtectiveOrderDetailModal.vue";
import { ProtectiveOrdersPanel } from "../src/features/protection";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function protectiveRow(overrides: Partial<ProtectiveOrderView> = {}): ProtectiveOrderView {
  return {
    id: 1,
    protective_id: "po-1",
    owner_id: 1,
    account_id: 1,
    instance_id: null,
    parent_order_id: null,
    roll_plan_id: null,
    roll_source_protective_id: null,
    contract: "rb2701",
    symbol: "rb",
    position_direction: "LONG",
    kind: "STOP_LOSS",
    trigger_price: "2900",
    trigger_when: "LTE",
    quantity: "2",
    trailing_mode: "NONE",
    trail_distance: null,
    trail_reference: null,
    oco_group: null,
    status: "ARMED",
    created_by: "manual",
    triggered_at: null,
    trigger_quote_source: null,
    trigger_quote_ts: null,
    executed_order_id: null,
    error: null,
    created_at: "2026-01-01T09:00:00",
    updated_at: "2026-01-01T09:05:00",
    ...overrides,
  };
}

async function mountDetail(row: ProtectiveOrderView): Promise<ReturnType<typeof mount>> {
  const wrapper = mount(ProtectiveOrderDetailModal, {
    attachTo: document.body,
    props: { show: true, order: row, tickSize: 1 },
  });
  await flushPromises();
  return wrapper;
}

async function mountPanel(readOnly: boolean, rows: ProtectiveOrderView[]) {
  const pinia = createPinia();
  setActivePinia(pinia);
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/protective-orders")) {
        return jsonResponse({ protective_orders: rows, total: rows.length, page: 1, limit: 20 });
      }
      if (url.includes("/api/market/instruments")) {
        return jsonResponse({ instruments: [{ symbol: "rb", name: "螺纹钢", tick_size: "1" }] });
      }
      if (url.includes("/api/rolls")) return jsonResponse({ rolls: [] });
      return jsonResponse({});
    }),
  );
  const wrapper = mount(
    {
      components: { ProtectiveOrdersPanel, NMessageProvider },
      template: `<n-message-provider><ProtectiveOrdersPanel :account-id="1" :owner-id="null" :read-only="readOnly" :active="true" :refresh-token="0" /></n-message-provider>`,
      setup: () => ({ readOnly }),
    },
    { global: { plugins: [pinia] }, attachTo: document.body },
  );
  await flushPromises();
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("ProtectiveOrderDetailModal 字段展示", () => {
  it("展示关键字段（合约/类型/触发条件/来源/OCO/父订单/换月/触发来源/错误/时间）", async () => {
    const wrapper = await mountDetail(
      protectiveRow({
        instance_id: "sma-1",
        parent_order_id: "parent-1",
        oco_group: "oco-1",
        status: "TRIGGERED",
        trigger_quote_source: "ctp",
        trigger_quote_ts: "2026-01-01T09:03:00",
        roll_plan_id: "rp-1",
        roll_source_protective_id: "po-old",
        error: "PROTECTIVE_TD_UNAVAILABLE",
        trailing_mode: "TICKS",
        trail_distance: "5",
      }),
    );
    const text = document.body.textContent ?? "";
    expect(text).toContain("保护单详情");
    expect(text).toContain("rb2701");
    expect(text).toContain("止损");
    expect(text).toContain("最新价 ≤ 触发价");
    expect(text).toContain("2,900");
    expect(text).toContain("旧数据 · 5 tick");
    expect(text).toContain("oco-1");
    expect(text).toContain("parent-1");
    expect(text).toContain("策略 sma-1（manual）");
    expect(text).toContain("换月计划 rp-1");
    expect(text).toContain("源自 po-old");
    expect(text).toContain("CTP（2026-01-01 09:03:00）");
    expect(text).toContain("PROTECTIVE_TD_UNAVAILABLE");
    expect(text).toContain("2026-01-01 09:00:00");
    expect(text).toContain("2026-01-01 09:05:00");
    wrapper.unmount();
  });

  it("缺失字段显示「未知」，trailing NONE 显示「无」，不伪造 0", async () => {
    const wrapper = await mountDetail(
      protectiveRow({
        symbol: "",
        oco_group: null,
        parent_order_id: null,
        roll_plan_id: null,
        roll_source_protective_id: null,
        status: "CANCELLED",
        trigger_quote_source: null,
        error: null,
        created_at: "",
        updated_at: "",
      }),
    );
    const text = document.body.textContent ?? "";
    const value = (id: string) =>
      document.body.querySelector(`[data-testid="${id}"]`)?.textContent?.trim() ?? "";
    expect(text).toContain("未知");
    expect(value("protective-detail-trailing")).toBe("无");
    expect(value("protective-detail-created-at")).toBe("未知");
    expect(value("protective-detail-parent-order")).toBe("未知");
    wrapper.unmount();
  });

  it("详情只读：不提供撤销/更新等写操作", async () => {
    const wrapper = await mountDetail(protectiveRow());
    const text = document.body.textContent ?? "";
    expect(text).not.toContain("撤销");
    expect(text).not.toContain("更新触发价");
    expect(text).not.toContain("保存");
    wrapper.unmount();
  });
});

describe("ProtectiveOrdersPanel 行详情入口", () => {
  it("owner 只读时仍可打开详情，且无改价/撤销入口", async () => {
    const wrapper = await mountPanel(true, [protectiveRow({ instance_id: "sma-1" })]);
    const detail = wrapper.get('[data-testid="protective-detail"]');
    expect(wrapper.find('[data-testid="protective-detail"]').exists()).toBe(true);
    await detail.trigger("click");
    await flushPromises();

    expect(document.body.querySelector('[data-testid="protective-detail-body"]')).not.toBeNull();
    expect(document.body.textContent).toContain("保护单详情");
    expect(document.body.textContent).toContain("rb2701");
    expect(wrapper.findAll('[data-testid="protective-update-price"]')).toHaveLength(0);
    expect(wrapper.findAll('[data-testid="protective-cancel"]')).toHaveLength(0);
    wrapper.unmount();
  });

  it("策略维护单（只读）也能打开详情，不影响撤销等既有操作", async () => {
    const wrapper = await mountPanel(false, [
      protectiveRow({ id: 1, contract: "rb2701", instance_id: "sma-1" }),
    ]);
    const rows = wrapper.findAll('[data-testid="protective-row"]');
    expect(rows).toHaveLength(1);
    expect(wrapper.findAll('[data-testid="protective-update-price"]')).toHaveLength(0);
    expect(wrapper.findAll('[data-testid="protective-cancel"]')).toHaveLength(1);

    await wrapper.get('[data-testid="protective-detail"]').trigger("click");
    await flushPromises();
    expect(document.body.querySelector('[data-testid="protective-detail-body"]')).not.toBeNull();
    expect(document.body.textContent).toContain("策略 sma-1");
    wrapper.unmount();
  });
});
