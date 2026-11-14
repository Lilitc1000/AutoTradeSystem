/** 结算页顶部 tabs：权益（13 项指标 + 曲线）与结算记录（列表 + 详情）。
 *
 *  只验证结构调整没有丢功能：
 *  - 默认在“权益”：13 张指标卡、total_pnl 金额带正负号与颜色、旧后端缺字段显示 --；
 *  - “结算记录”：保留 settlement-row 与详情入口。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider, NSelect } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "../src/stores/auth";
import SettlementsView from "../src/views/SettlementsView.vue";

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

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

const ACCOUNT = {
  id: 11,
  owner_id: 1,
  name: "我的账号",
  broker_id: "9999",
  user_id: "admin",
  app_id: "app",
  md_front: "tcp://md",
  trade_front: "tcp://trade",
  is_active: true,
  has_auth_code: true,
  last_test_ok: null,
  last_test_at: null,
  last_test_msg: null,
  created_at: "2026-01-01T00:00:00",
};

const RECORD = {
  id: 1,
  account_id: 11,
  account_name: "我的账号",
  date: "2026-11-10T00:00:00+08:00",
  source: "ctp:11",
  diff_summary: {
    ok: true,
    position_diffs: [],
    local_position_count: 1,
    settlement_position_count: 1,
    equity: "1015000.50",
    cash: {},
  },
  imported_at: "2026-11-10T20:00:00",
};

/** 历史已删账号行：后端 account_id/account_name 均为 null。 */
const LEGACY_RECORD = {
  ...RECORD,
  id: 2,
  account_id: null,
  account_name: null,
  date: "2026-11-09T00:00:00+08:00",
  source: "legacy",
};

function baseMetrics(includeTotalPnl: boolean): Record<string, unknown> {
  return {
    ...(includeTotalPnl ? { total_pnl: "1500.50" } : {}),
    total_return: "0.1",
    annual_return: "0.2",
    max_drawdown: "-0.03",
    max_drawdown_duration_days: 2,
    sharpe: "1.1",
    sortino: "1.2",
    calmar: "0.8",
    profit_factor: null,
    win_rate: "0.5",
    expectancy: "100",
    trade_count: 3,
    max_consecutive_losses: 1,
  };
}

function installFetch(includeTotalPnl: boolean): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/trading/settlements/equity-curve")) {
        return jsonResponse({
          account_id: 11,
          range: { start: "2026-11-09", end: "2026-11-10" },
          points: [],
          metrics: baseMetrics(includeTotalPnl),
          missing: { days_without_equity: 0, insufficient_points: true },
          metrics_source: "settlements",
        });
      }
      if (url.includes("/api/trading/settlements?")) {
        return jsonResponse({ settlements: [RECORD], account_id: 11, aggregate: false });
      }
      if (url.includes("/api/accounts")) {
        return jsonResponse({ accounts: [ACCOUNT] });
      }
      return jsonResponse({});
    }),
  );
}

async function mountView(role: "admin" | "user" = "admin") {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "admin", role };
  const wrapper = mount(
    {
      components: { SettlementsView, NMessageProvider },
      template: `<n-message-provider><SettlementsView /></n-message-provider>`,
    },
    { global: { plugins: [pinia] } },
  );
  await flushPromises();
  await flushPromises();
  return wrapper;
}

/** 结算列表请求：单账号返回 RECORD；aggregate 行由调用方给出。
 *
 *  普通用户 aggregate 后端只返回本人现存账号（无 account_name=null 行）；
 *  admin aggregate 才是全量，可能含 account_id/account_name 均为 null 的历史行。
 */
function installAggregateFetch(
  aggregateRows: unknown[] = [RECORD],
  aggregateScope: "self" | "aggregate" = "self",
): string[] {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url);
      if (url.includes("/api/trading/settlements/equity-curve")) {
        return jsonResponse({
          account_id: 11,
          range: { start: "2026-11-09", end: "2026-11-10" },
          points: [],
          metrics: baseMetrics(true),
          missing: { days_without_equity: 0, insufficient_points: true },
          metrics_source: "settlements",
        });
      }
      if (url.includes("/api/trading/settlements")) {
        if (url.includes("aggregate=true")) {
          return jsonResponse({
            settlements: aggregateRows,
            account_id: null,
            owner_id: 1,
            scope: aggregateScope,
            aggregate: true,
          });
        }
        return jsonResponse({ settlements: [RECORD], account_id: 11, aggregate: false });
      }
      if (url.includes("/api/accounts")) return jsonResponse({ accounts: [ACCOUNT] });
      return jsonResponse({});
    }),
  );
  return calls;
}

function scopeSelect(wrapper: ReturnType<typeof mount>) {
  return wrapper
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === "settlements-scope")!;
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("SettlementsView 顶部 tabs", () => {
  it("默认权益：13 项指标、total_pnl 正负色；记录 tab 保留列表", async () => {
    installFetch(true);
    const wrapper = await mountView();

    const tabs = wrapper.findAll(".n-tabs-tab");
    expect(tabs.map((tab) => tab.text())).toEqual(["权益", "结算记录"]);

    expect(wrapper.findAll('[data-testid="settlements-metrics"] .metric')).toHaveLength(13);
    const totalPnl = wrapper.get('[data-testid="settlement-metric-total_pnl"]');
    expect(totalPnl.text()).toContain("+1,500.50");
    expect(totalPnl.get(".metric-value").classes()).toContain("text-up");

    // 记录列表在第二个 tab，但结构与 testid 保留（切换后可见）。
    expect(wrapper.find('[data-testid="settlement-row"]').exists()).toBe(true);
    await tabs[1].trigger("click");
    await flushPromises();
    expect(wrapper.get('[data-testid="settlement-row"]').text()).toContain("2026-11-10");
    expect(wrapper.get('[data-testid="settlement-row"]').text()).toContain("我的账号");

    wrapper.unmount();
  });

  it("旧后端无 total_pnl：显示 --，不伪造 0", async () => {
    installFetch(false);
    const wrapper = await mountView();

    const totalPnl = wrapper.get('[data-testid="settlement-metric-total_pnl"]');
    expect(totalPnl.text()).toContain("总盈亏");
    expect(totalPnl.text()).toContain("--");
    expect(totalPnl.get(".metric-value").classes()).not.toContain("text-up");
    expect(totalPnl.get(".metric-value").classes()).not.toContain("text-down");

    wrapper.unmount();
  });
});

describe("SettlementsView 结算总视图（R-17.3）", () => {
  it("普通用户可切全部账号：aggregate=true 且不带 account_id，只返回本人现存账号", async () => {
    const calls = installAggregateFetch([RECORD]);
    const wrapper = await mountView("user");

    // 默认仍按当前激活账号单账号查询。
    expect(calls.some((url) => url.includes("/api/trading/settlements?account_id=11"))).toBe(true);
    expect(scopeSelect(wrapper).props("value")).toBe("account");

    scopeSelect(wrapper).vm.$emit("update:value", "all");
    await flushPromises();
    await flushPromises();

    const aggregateCall = calls.find(
      (url) => url.includes("/api/trading/settlements?") && url.includes("aggregate=true"),
    );
    expect(aggregateCall).toBeTruthy();
    expect(aggregateCall).not.toContain("account_id=");
    expect(aggregateCall).toContain("limit=50");

    const rows = wrapper.findAll('[data-testid="settlement-row"]');
    expect(rows).toHaveLength(1);
    expect(rows[0].get('[data-testid="settlement-account"]').text()).toBe("我的账号");
    // 普通用户 aggregate 不返回 account_id=NULL 历史行，页面不承诺“已删除账号”。
    expect(wrapper.text()).not.toContain("已删除账号");

    wrapper.unmount();
  });

  it("admin 全量：可以出现 account_id=null 历史行，显示“已删除账号”", async () => {
    const calls = installAggregateFetch([RECORD, LEGACY_RECORD], "aggregate");
    const wrapper = await mountView("admin");

    scopeSelect(wrapper).vm.$emit("update:value", "all");
    await flushPromises();
    await flushPromises();

    const aggregateCall = calls.find(
      (url) => url.includes("/api/trading/settlements?") && url.includes("aggregate=true"),
    );
    expect(aggregateCall).toBeTruthy();
    expect(aggregateCall).not.toContain("account_id=");

    const rows = wrapper.findAll('[data-testid="settlement-row"]');
    expect(rows).toHaveLength(2);
    expect(rows[0].get('[data-testid="settlement-account"]').text()).toBe("我的账号");
    // account_name=null（账号已删/历史行）不得显示为空或内部 ID。
    expect(rows[1].get('[data-testid="settlement-account"]').text()).toBe("已删除账号");
    expect(rows[1].text()).not.toContain("#");

    wrapper.unmount();
  });

  it("无激活账号时切“全部账号”仍可查询，不显示“未激活”空态", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        calls.push(url);
        if (url.includes("/api/trading/settlements/equity-curve")) {
          return jsonResponse({
            account_id: 0,
            range: { start: null, end: null },
            points: [],
            metrics: baseMetrics(true),
            missing: { days_without_equity: 0, insufficient_points: true },
            metrics_source: "settlements",
          });
        }
        if (url.includes("/api/trading/settlements")) {
          // 普通用户 aggregate 只覆盖本人现存账号；没有账号时自然没有记录。
          return jsonResponse({
            settlements: [],
            account_id: null,
            owner_id: 1,
            scope: "self",
            aggregate: true,
          });
        }
        // 本人无任何交易账号：activeId=null。
        if (url.includes("/api/accounts")) return jsonResponse({ accounts: [] });
        return jsonResponse({});
      }),
    );

    const wrapper = await mountView("user");
    expect(wrapper.find('[data-testid="no-active-account"]').exists()).toBe(true);

    scopeSelect(wrapper).vm.$emit("update:value", "all");
    await flushPromises();
    await flushPromises();

    expect(calls.some((url) => url.includes("/api/trading/settlements?aggregate=true"))).toBe(true);
    expect(wrapper.find('[data-testid="no-active-account"]').exists()).toBe(false);
    expect(wrapper.text()).toContain("全部账号还没有结算记录");
    expect(wrapper.text()).not.toContain("已删除账号");

    wrapper.unmount();
  });
});
