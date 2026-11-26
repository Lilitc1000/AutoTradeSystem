/** 结算页顶部 tabs：权益（13 项指标 + 曲线）与结算记录（列表 + 详情）。
 *
 *  覆盖结构调整没有丢功能 + 第一批筛选/分页：
 *  - 默认在“权益”：13 张指标卡、total_pnl 金额带正负号与颜色、旧后端缺字段显示 --；
 *  - “结算记录”：保留 settlement-row 与详情入口；
 *  - 记录筛选默认当前激活账号，支持本人具体账号/全部账号、日期范围与后端分页。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NDatePicker, NMessageProvider, NPagination, NSelect } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "../src/stores/auth";
import { settlementCsvFilename } from "../src/api/settlements";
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

/** 同一 owner 的第二个账号（未激活）：用于“本人具体账号筛选”。 */
const ACCOUNT_2 = {
  ...ACCOUNT,
  id: 12,
  name: "第二账号",
  is_active: false,
};

/** 其他 owner 的账号：普通用户筛选不得出现（admin 的 accounts 列表可能混入）。 */
const OTHER_ACCOUNT = {
  ...ACCOUNT,
  id: 21,
  owner_id: 2,
  name: "他人账号",
  is_active: false,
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

/** 详情默认响应（Wave S2-C）：资金有内容，其余板块 absent。 */
function detailBody(id: number, overrides: Record<string, unknown> = {}): Record<string, unknown> {
  const base = id === 2 ? LEGACY_RECORD : RECORD;
  return {
    ...base,
    sections_status: "parsed",
    sections: {
      funds: {
        status: "parsed",
        reason: null,
        items: [
          { key: "equity", label: "客户权益", value: "1015000.50" },
          { key: "available", label: "可用资金", value: "980000" },
        ],
      },
      trades: { status: "absent", reason: null, rows: null },
      positions: { status: "absent", reason: null, rows: null },
    },
    parse_warnings: [],
    exportable: true,
    source_kind: "formal",
    ...overrides,
  };
}

/** 详情/导出路径必须在列表前匹配：详情 URL 无 `?`，导出以 /export.csv 结尾。 */
const DETAIL_RE = /\/api\/trading\/settlements\/(\d+)$/;
const EXPORT_RE = /\/api\/trading\/settlements\/(\d+)\/export\.csv$/;

function csvResponse(body = "板块,序号\r\n"): Response {
  return new Response(body, {
    status: 200,
    headers: {
      "Content-Type": "text/csv; charset=utf-8",
      "Content-Disposition": 'attachment; filename="settlement-1-20261110.csv"',
    },
  });
}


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

interface ListMockOptions {
  rows?: unknown[];
  total?: number;
  accounts?: unknown[];
}

function installFetch(includeTotalPnl: boolean, options: ListMockOptions = {}): string[] {
  const calls: string[] = [];
  const rows = options.rows ?? [RECORD];
  const total = options.total ?? rows.length;
  const accountRows = options.accounts ?? [ACCOUNT, ACCOUNT_2];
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
          metrics: baseMetrics(includeTotalPnl),
          missing: { days_without_equity: 0, insufficient_points: true },
          metrics_source: "settlements",
        });
      }
      const exportMatch = EXPORT_RE.exec(url);
      if (exportMatch) return csvResponse();
      const detailMatch = DETAIL_RE.exec(url);
      if (detailMatch) return jsonResponse(detailBody(Number(detailMatch[1])));
      if (url.includes("/api/trading/settlements?")) {
        const query = new URL(url, "http://localhost").searchParams;
        const aggregate = query.get("aggregate") === "true";
        const accountId = query.get("account_id");
        return jsonResponse({
          settlements: rows,
          account_id: aggregate ? null : accountId ? Number(accountId) : null,
          aggregate,
          total,
          page: Number(query.get("page") ?? 1),
          limit: Number(query.get("limit") ?? 50),
        });
      }
      if (url.includes("/api/accounts")) {
        return jsonResponse({ accounts: accountRows });
      }
      return jsonResponse({});
    }),
  );
  return calls;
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
      const exportMatch = EXPORT_RE.exec(url);
      if (exportMatch) return csvResponse();
      const detailMatch = DETAIL_RE.exec(url);
      if (detailMatch) return jsonResponse(detailBody(Number(detailMatch[1])));
      if (url.includes("/api/trading/settlements")) {
        const query = new URL(url, "http://localhost").searchParams;
        const paging = {
          total: query.get("aggregate") === "true" ? aggregateRows.length : 1,
          page: Number(query.get("page") ?? 1),
          limit: Number(query.get("limit") ?? 50),
        };
        if (url.includes("aggregate=true")) {
          return jsonResponse({
            settlements: aggregateRows,
            account_id: null,
            owner_id: 1,
            scope: aggregateScope,
            aggregate: true,
            ...paging,
          });
        }
        return jsonResponse({ settlements: [RECORD], account_id: 11, aggregate: false, ...paging });
      }
      if (url.includes("/api/accounts")) return jsonResponse({ accounts: [ACCOUNT, ACCOUNT_2] });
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

function pageSizeSelect(wrapper: ReturnType<typeof mount>) {
  return wrapper
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === "settlements-page-size")!;
}

function rangePicker(wrapper: ReturnType<typeof mount>) {
  return wrapper
    .findAllComponents(NDatePicker)
    .find((item) => item.attributes("data-testid") === "settlements-record-range")!;
}

function pagination(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAllComponents(NPagination)[0];
}

/** 只取结算列表请求（排除权益曲线）。 */
function listCalls(calls: string[]): string[] {
  return calls.filter((url) => url.includes("/api/trading/settlements?"));
}

function ymd(ts: number): string {
  const d = new Date(ts);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function optionLabels(options: unknown[]): string[] {
  return options.flatMap((option) => {
    const item = option as { type?: string; label?: string; children?: unknown[] };
    if (item.type === "group") return optionLabels(item.children ?? []);
    return item.label ? [item.label] : [];
  });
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

    // 默认仍按当前激活账号单账号查询（不是“全部账号”），并带第一页分页。
    expect(calls.some((url) => url.includes("/api/trading/settlements?account_id=11"))).toBe(true);
    expect(listCalls(calls)[0]).toContain("page=1");
    expect(scopeSelect(wrapper).props("value")).toBe("active");

    scopeSelect(wrapper).vm.$emit("update:value", "all");
    await flushPromises();
    await flushPromises();

    const aggregateCall = calls.find(
      (url) => url.includes("/api/trading/settlements?") && url.includes("aggregate=true"),
    );
    expect(aggregateCall).toBeTruthy();
    expect(aggregateCall).not.toContain("account_id=");
    expect(aggregateCall).toContain("limit=20");
    expect(aggregateCall).toContain("page=1");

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
            total: 0,
            page: 1,
            limit: 20,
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

describe("SettlementsView 记录筛选与分页", () => {
  it("默认当前激活账号：account_id/page/limit 正确，并显示后端 total", async () => {
    const calls = installFetch(true, { total: 45 });
    const wrapper = await mountView("admin");

    const first = listCalls(calls)[0];
    expect(first).toContain("account_id=11");
    expect(first).toContain("page=1");
    expect(first).toContain("limit=20");
    expect(first).not.toContain("start_date=");
    expect(scopeSelect(wrapper).props("value")).toBe("active");
    expect(wrapper.get('[data-testid="settlements-total"]').text()).toBe("共 45 条");

    wrapper.unmount();
  });

  it("本人具体账号筛选：传 account_id 并回到第 1 页", async () => {
    const calls = installFetch(true, { total: 45 });
    const wrapper = await mountView("admin");

    pagination(wrapper).vm.$emit("update:page", 3);
    await flushPromises();
    await flushPromises();
    expect(listCalls(calls).at(-1)).toContain("page=3");

    scopeSelect(wrapper).vm.$emit("update:value", 12);
    await flushPromises();
    await flushPromises();

    const last = listCalls(calls).at(-1)!;
    expect(last).toContain("account_id=12");
    expect(last).toContain("page=1");
    expect(last).toContain("limit=20");

    wrapper.unmount();
  });

  it("普通用户账号下拉只列本人账号", async () => {
    installFetch(true, { accounts: [ACCOUNT, ACCOUNT_2, OTHER_ACCOUNT] });
    const wrapper = await mountView("user");

    const labels = optionLabels(scopeSelect(wrapper).props("options") as unknown[]);
    expect(labels).toContain("第二账号");
    expect(labels).not.toContain("他人账号");

    wrapper.unmount();
  });

  it("日期范围传 YYYY-MM-DD 的 start_date/end_date；清空后不再传", async () => {
    const calls = installFetch(true, { total: 45 });
    const wrapper = await mountView("admin");
    const range: [number, number] = [
      new Date(2026, 10, 1).getTime(),
      new Date(2026, 10, 10).getTime(),
    ];

    rangePicker(wrapper).vm.$emit("update:value", range);
    await flushPromises();
    await flushPromises();

    let last = listCalls(calls).at(-1)!;
    expect(last).toContain(`start_date=${ymd(range[0])}`);
    expect(last).toContain(`end_date=${ymd(range[1])}`);
    expect(last).toContain("page=1");

    rangePicker(wrapper).vm.$emit("update:value", null);
    await flushPromises();
    await flushPromises();

    last = listCalls(calls).at(-1)!;
    expect(last).not.toContain("start_date=");
    expect(last).not.toContain("end_date=");

    wrapper.unmount();
  });

  it("分页：翻页请求对应 page；每页大小变化回到第 1 页并传 limit", async () => {
    const calls = installFetch(true, { total: 45 });
    const wrapper = await mountView("admin");

    pagination(wrapper).vm.$emit("update:page", 2);
    await flushPromises();
    await flushPromises();
    let last = listCalls(calls).at(-1)!;
    expect(last).toContain("page=2");
    expect(last).toContain("limit=20");

    pageSizeSelect(wrapper).vm.$emit("update:value", 50);
    await flushPromises();
    await flushPromises();
    last = listCalls(calls).at(-1)!;
    expect(last).toContain("page=1");
    expect(last).toContain("limit=50");

    wrapper.unmount();
  });

  it("日期变化同样回到第 1 页", async () => {
    const calls = installFetch(true, { total: 45 });
    const wrapper = await mountView("admin");

    pagination(wrapper).vm.$emit("update:page", 3);
    await flushPromises();
    await flushPromises();
    expect(listCalls(calls).at(-1)).toContain("page=3");

    rangePicker(wrapper).vm.$emit("update:value", [
      new Date(2026, 10, 1).getTime(),
      new Date(2026, 10, 2).getTime(),
    ]);
    await flushPromises();
    await flushPromises();

    const last = listCalls(calls).at(-1)!;
    expect(last).toContain("page=1");
    expect(last).toContain("start_date=");

    wrapper.unmount();
  });
});

/** Wave S2-C：自定义详情/导出响应，列表仍走默认单账号查询。 */
function installDetailFetch(
  detail: Record<string, unknown> | (() => Response),
  options: { rows?: unknown[]; exportResponse?: () => Response } = {},
): string[] {
  const calls: string[] = [];
  const rows = options.rows ?? [RECORD];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url);
      if (url.includes("/api/trading/settlements/equity-curve")) {
        return jsonResponse({
          account_id: 11,
          range: { start: null, end: null },
          points: [],
          metrics: baseMetrics(true),
          missing: { days_without_equity: 0, insufficient_points: true },
          metrics_source: "settlements",
        });
      }
      if (EXPORT_RE.test(url)) {
        return options.exportResponse ? options.exportResponse() : csvResponse();
      }
      if (DETAIL_RE.test(url)) {
        return typeof detail === "function" ? detail() : jsonResponse(detail);
      }
      if (url.includes("/api/trading/settlements?")) {
        return jsonResponse({
          settlements: rows,
          account_id: 11,
          aggregate: false,
          total: rows.length,
          page: 1,
          limit: 20,
        });
      }
      if (url.includes("/api/accounts")) return jsonResponse({ accounts: [ACCOUNT, ACCOUNT_2] });
      return jsonResponse({});
    }),
  );
  return calls;
}

function stubObjectUrl() {
  const create = vi.fn(() => "blob:mock-url");
  const revoke = vi.fn();
  const originalCreate = URL.createObjectURL;
  const originalRevoke = URL.revokeObjectURL;
  URL.createObjectURL = create;
  URL.revokeObjectURL = revoke;
  return {
    create,
    revoke,
    restore: () => {
      URL.createObjectURL = originalCreate;
      URL.revokeObjectURL = originalRevoke;
    },
  };
}

describe("SettlementsView 详情板块（S2-C）", () => {
  it("选中记录后按 id 拉详情；快速切换只保留最后一次响应", async () => {
    const pending = new Map<number, (resp: Response) => void>();
    const calls: string[] = [];
    const rows = [RECORD, { ...RECORD, id: 2, account_id: 12, date: "2026-11-08T00:00:00+08:00" }];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        calls.push(url);
        if (url.includes("/api/trading/settlements/equity-curve")) {
          return jsonResponse({
            account_id: 11,
            range: { start: null, end: null },
            points: [],
            metrics: baseMetrics(true),
            missing: { days_without_equity: 0, insufficient_points: true },
            metrics_source: "settlements",
          });
        }
        const match = DETAIL_RE.exec(url);
        if (match) {
          const id = Number(match[1]);
          return new Promise<Response>((resolve) => pending.set(id, resolve));
        }
        if (url.includes("/api/trading/settlements?")) {
          return jsonResponse({
            settlements: rows,
            account_id: 11,
            aggregate: false,
            total: rows.length,
            page: 1,
            limit: 20,
          });
        }
        if (url.includes("/api/accounts")) return jsonResponse({ accounts: [ACCOUNT, ACCOUNT_2] });
        return jsonResponse({});
      }),
    );

    const wrapper = await mountView("admin");
    await flushPromises();
    // 默认选中第一行 → 已发出详情 1。
    expect(calls.some((url) => url.endsWith("/api/trading/settlements/1"))).toBe(true);

    await wrapper.findAll('[data-testid="settlement-row"]')[1].trigger("click");
    await flushPromises();
    expect(calls.some((url) => url.endsWith("/api/trading/settlements/2"))).toBe(true);

    // 旧响应晚到：必须被序号丢弃，不能覆盖新选中行。
    pending.get(1)?.(
      jsonResponse(
        detailBody(1, {
          sections: {
            trades: {
              status: "parsed",
              reason: null,
              rows: [{ contract: "OLD-CONTRACT", direction: "SHORT", offset: "CLOSE", quantity: "9" }],
            },
          },
        }),
      ),
    );
    pending.get(2)?.(
      jsonResponse(
        detailBody(2, {
          sections: {
            trades: {
              status: "parsed",
              reason: null,
              rows: [{ contract: "NEW-CONTRACT", direction: "LONG", offset: "OPEN", quantity: "2" }],
            },
          },
        }),
      ),
    );
    await flushPromises();

    const text = wrapper.get('[data-testid="settlement-sections"]').text();
    expect(text).toContain("NEW-CONTRACT");
    expect(text).not.toContain("OLD-CONTRACT");

    wrapper.unmount();
  });

  it("funds 已解析时隐藏对账资金摘要，只展示结算单资金状况", async () => {
    installDetailFetch(detailBody(1));
    const wrapper = await mountView("admin");

    expect(wrapper.text()).toContain("结算详情（对账差异）");
    expect(wrapper.text()).not.toContain("对账资金摘要");
    expect(wrapper.find('[data-testid="settlement-reconcile-cash"]').exists()).toBe(false);
    expect(wrapper.text()).toContain("结算单板块");
    expect(wrapper.get('[data-testid="settlement-section-funds"]').text()).toContain(
      "结算单资金状况",
    );

    wrapper.unmount();
  });

  it("funds 不可用时回退展示对账摘要；已知 cash key 转中文、未知保留", async () => {
    const rowWithCash = {
      ...RECORD,
      diff_summary: {
        ...RECORD.diff_summary,
        cash: { balance: "1000000", margin: "200000", unknown_field: "1" },
      },
    };
    // 缺 sections_status = 旧后端降级：funds 不存在，摘要必须回退可见。
    installDetailFetch({ ...RECORD }, { rows: [rowWithCash] });
    const wrapper = await mountView("admin");

    const detailHeader = wrapper
      .findAll(".n-collapse-item__header-main")
      .find((header) => header.text().includes("结算详情（对账差异）"));
    expect(detailHeader, "结算详情折叠标题存在").toBeTruthy();
    await detailHeader!.trigger("click");
    await flushPromises();

    const cash = wrapper.get('[data-testid="settlement-reconcile-cash"]');
    expect(cash.text()).toContain("期末结存");
    expect(cash.text()).toContain("保证金占用");
    expect(cash.text()).toContain("unknown_field");
    expect(cash.text()).not.toContain("balance");

    wrapper.unmount();
  });

  it("parsed 板块渲染 + 方向/开平中文映射；absent 不显示、unparsed 给中文原因", async () => {
    installDetailFetch(
      detailBody(1, {
        sections: {
          funds: {
            status: "parsed",
            reason: null,
            items: [{ key: "equity", label: "客户权益", value: "1015000.50" }],
          },
          trades: {
            status: "parsed",
            reason: null,
            rows: [
              {
                date: "2026-11-10",
                contract: "rb2701",
                direction: "LONG",
                offset: "OPEN",
                quantity: "2",
                price: "3500",
                amount: "70000",
                fee: "10.5",
                close_pnl: null,
              },
              {
                date: "2026-11-10",
                contract: "ag2701",
                direction: "SHORT",
                offset: "CLOSE_TODAY",
                quantity: "1",
                price: "8000",
                amount: "40000",
                fee: "4",
                close_pnl: "120.5",
              },
            ],
          },
          closes: { status: "unparsed", reason: "header_unrecognized", rows: null },
          positions: { status: "absent", reason: null, rows: null },
        },
      }),
    );
    const wrapper = await mountView("admin");

    const funds = wrapper.get('[data-testid="settlement-section-funds"]');
    expect(funds.text()).toContain("客户权益");
    expect(funds.text()).toContain("1015000.50");

    // 折叠板块默认只展开第一个；展开成交明细后断言内容。
    const trades = wrapper.get('[data-testid="settlement-section-trades"]');
    await trades.get(".n-collapse-item__header-main").trigger("click");
    await flushPromises();
    expect(trades.text()).toContain("rb2701");
    expect(trades.text()).toContain("多");
    expect(trades.text()).toContain("开仓");
    expect(trades.text()).toContain("空");
    expect(trades.text()).toContain("平今");
    // 空值显示 --，不渲染 null/NaN。
    expect(trades.text()).toContain("--");
    expect(trades.text()).not.toContain("null");
    // 数值列右对齐 + 等宽。
    expect(trades.find("td.numeric.num").exists()).toBe(true);

    expect(wrapper.find('[data-testid="settlement-section-positions"]').exists()).toBe(false);
    const unparsed = wrapper.get('[data-testid="settlement-unparsed-closes"]');
    expect(unparsed.text()).toContain("平仓明细");
    expect(unparsed.text()).toContain("表头未识别");

    wrapper.unmount();
  });

  it("partial：显式提示且已解析板块照常展示", async () => {
    installDetailFetch(
      detailBody(1, {
        sections_status: "partial",
        sections: {
          funds: { status: "parsed", reason: null, items: [{ label: "客户权益", value: "100" }] },
          delivery: { status: "unparsed", reason: "text_truncated", rows: null },
        },
      }),
    );
    const wrapper = await mountView("admin");

    expect(wrapper.get('[data-testid="settlement-sections-partial"]').text()).toContain("部分板块未能解析");
    expect(wrapper.get('[data-testid="settlement-section-funds"]').text()).toContain("客户权益");
    expect(wrapper.get('[data-testid="settlement-unparsed-delivery"]').text()).toContain("原文内容不完整");

    wrapper.unmount();
  });

  it("raw_missing：提示原文未留存，不伪造空表；无 exportable 时禁用导出", async () => {
    installDetailFetch(
      detailBody(1, { sections_status: "raw_missing", sections: null, exportable: false }),
    );
    const wrapper = await mountView("admin");

    expect(wrapper.get('[data-testid="settlement-sections-raw-missing"]').text()).toContain(
      "原始结算单未留存",
    );
    expect(wrapper.find('[data-testid="settlement-sections-empty"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="settlement-section-trades"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="settlement-export"]').attributes("disabled")).toBeDefined();
    expect(wrapper.get('[data-testid="settlement-export-hint"]').text()).toContain("无可导出内容");

    wrapper.unmount();
  });

  it("legacy_missing：旧行只提示摘要；有派生持仓时标注来自导入留档", async () => {
    installDetailFetch(
      detailBody(1, {
        sections_status: "legacy_missing",
        derived_from: "settlement_positions",
        sections: {
          positions: {
            status: "parsed",
            reason: null,
            derived_from: "settlement_positions",
            rows: [{ contract: "rb2701", direction: "SHORT", quantity: "1", avg_price: "3400" }],
          },
        },
      }),
    );
    const wrapper = await mountView("admin");

    expect(wrapper.get('[data-testid="settlement-sections-legacy"]').text()).toContain(
      "历史记录仅保留对账摘要",
    );
    const positions = wrapper.get('[data-testid="settlement-section-positions"]');
    expect(positions.text()).toContain("持仓明细（来自导入留档）");
    expect(wrapper.get('[data-testid="settlement-derived-note"]').text()).toContain("来自导入留档");

    wrapper.unmount();
  });

  it("旧后端详情缺 sections_status：提示仅剩对账摘要，不渲染板块/导出", async () => {
    installDetailFetch({ ...RECORD });
    const wrapper = await mountView("admin");

    expect(wrapper.get('[data-testid="settlement-detail-legacy"]').text()).toContain(
      "历史记录仅保留对账摘要",
    );
    expect(wrapper.find('[data-testid="settlement-section-funds"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="settlement-export"]').exists()).toBe(false);

    wrapper.unmount();
  });

  it("详情 404（旧后端/无权）：保留摘要、提示仅剩对账摘要，隐藏导出", async () => {    installDetailFetch(
      () =>
        new Response(JSON.stringify({ detail: { code: "SETTLEMENT_NOT_FOUND", message: "不存在" } }), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        }),
    );
    const wrapper = await mountView("admin");

    expect(wrapper.get('[data-testid="settlement-detail-legacy"]').text()).toContain(
      "历史记录仅保留对账摘要",
    );
    expect(wrapper.find('[data-testid="settlement-export"]').exists()).toBe(false);
    // 列表摘要仍在，不白屏。
    expect(wrapper.get(".detail-title").text()).toContain("2026-11-10");

    wrapper.unmount();
  });

  it("详情失败：显示完整板块加载失败 + 重试，保留列表摘要", async () => {
    const calls = installDetailFetch(
      () =>
        new Response(JSON.stringify({ detail: "internal error" }), {
          status: 500,
          headers: { "Content-Type": "application/json" },
        }),
    );
    const wrapper = await mountView("admin");

    const errorBox = wrapper.get('[data-testid="settlement-detail-error"]');
    expect(errorBox.text()).toContain("完整板块加载失败");
    expect(wrapper.get(".detail-title").text()).toContain("2026-11-10");

    const before = calls.filter((url) => DETAIL_RE.test(url)).length;
    await wrapper.get('[data-testid="settlement-detail-retry"]').trigger("click");
    await flushPromises();
    expect(calls.filter((url) => DETAIL_RE.test(url)).length).toBeGreaterThan(before);

    wrapper.unmount();
  });

  it("导出 CSV：fetch→blob 按 Content-Disposition 文件名触发下载", async () => {
    const calls = installDetailFetch(detailBody(1));
    const objectUrl = stubObjectUrl();
    let downloaded = "";
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        downloaded = this.download;
      });
    try {
      const wrapper = await mountView("admin");
      await wrapper.get('[data-testid="settlement-export"]').trigger("click");
      await flushPromises();

      expect(calls.some((url) => EXPORT_RE.test(url))).toBe(true);
      expect(objectUrl.create).toHaveBeenCalledTimes(1);
      expect(downloaded).toBe("settlement-1-20261110.csv");
      expect(objectUrl.revoke).toHaveBeenCalledWith("blob:mock-url");
      expect(wrapper.find('[data-testid="settlement-export-error"]').exists()).toBe(false);
      // 后端未给 Content-Disposition 时的回退文件名。
      expect(settlementCsvFilename(7, "2026-11-09T00:00:00+08:00")).toBe(
        "settlement-7-20261109.csv",
      );

      wrapper.unmount();
    } finally {
      click.mockRestore();
      objectUrl.restore();
    }
  });

  it("导出失败：解析错误体显示中文提示，不白屏", async () => {
    installDetailFetch(detailBody(1), {
      exportResponse: () =>
        new Response(
          JSON.stringify({
            detail: { code: "SETTLEMENT_EXPORT_EMPTY", message: "该结算单没有可导出的板块或持仓" },
          }),
          { status: 422, headers: { "Content-Type": "application/json" } },
        ),
    });
    const wrapper = await mountView("admin");
    await wrapper.get('[data-testid="settlement-export"]').trigger("click");
    await flushPromises();

    const errorBox = wrapper.get('[data-testid="settlement-export-error"]');
    expect(errorBox.text()).toContain("没有可导出的板块或持仓");
    // 按钮可再次点击（loading 已复位）。
    expect(wrapper.get('[data-testid="settlement-export"]').attributes("disabled")).toBeUndefined();

    wrapper.unmount();
  });
});
