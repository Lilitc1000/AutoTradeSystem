/** B-5 回测复权方式（组件级定向测试）。
 *
 *  覆盖：
 *  - 新建回测默认提交 roll_adjust=ratio；改选 difference 后载荷跟随；
 *  - 报告展示实际生效口径；IR 报告 applicable=false 时明确“不适用”，
 *    不把请求的 ratio 冒充已生效；
 *  - 历史报告缺字段仍显示“历史任务未记录”。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider, NSelect } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BacktestReport, BacktestRunSummary } from "../src/api/backtest";
import { ROLL_ADJUST_OPTIONS } from "../src/features/backtest";
import { useAuthStore } from "../src/stores/auth";
import BacktestView from "../src/features/backtest/BacktestView.vue";
import { createFetchStub, jsonResponse } from "./helpers/http";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

type FetchCall = { url: string; method: string; body: unknown };

const INSTRUMENTS = {
  instruments: [
    {
      symbol: "rb",
      name: "螺纹钢",
      exchange: "SHFE",
      multiplier: "10",
      tick_size: "1",
      last_close: 3500,
      prev_close: 3480,
      change_pct: 0.5,
      liquidity_group: "RETAIL",
      default_selected: true,
    },
  ],
  liquidity_meta: { stale: false, default_symbols: ["rb"] },
};

const STRATEGY = {
  id: 1,
  strategy_id: "strat-1",
  name: "测试策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
  current_version: 1,
  source_template_key: "DEFAULT_TREND_ATR",
};

const DETAIL = {
  ...STRATEGY,
  code: "class S: pass",
  params_schema: {},
  versions: [
    {
      version: 1,
      params: {},
      code: "class S: pass",
      code_hash: null,
      params_schema: {},
      changelog: "",
      created_at: "2026-11-13T00:00:00",
    },
  ],
};

const RUN: BacktestRunSummary = {
  run_id: "run-1",
  owner_id: 1,
  strategy_id: "strat-1",
  strategy_name: "测试策略",
  param_version: 1,
  universe: ["rb"],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-11-13T02:00:00",
  start_date: "2026-11-09T00:00:00",
  end_date: "2026-11-13T00:00:00",
  started_at: "2026-11-13T02:00:00",
  finished_at: "2026-11-13T02:05:00",
};

let calls: FetchCall[] = [];
let reportConfig: BacktestReport["config"] = {};
let wrappers: ReturnType<typeof mount>[] = [];

const backtestRollAdjustFetch = createFetchStub([
  ({ url, method, init }) => {
    calls.push({
      url,
      method,
      body: init?.body ? JSON.parse(String(init.body)) : null,
    });
    if (url.includes("/api/strategies/templates")) {
      return Promise.resolve(jsonResponse({ templates: [] }));
    }
    if (/\/api\/strategies\/strat-1$/.test(url)) return Promise.resolve(jsonResponse(DETAIL));
    if (url.includes("/api/strategies")) {
      return Promise.resolve(jsonResponse({ strategies: [STRATEGY] }));
    }
    if (url.includes("/api/market/instruments")) return Promise.resolve(jsonResponse(INSTRUMENTS));
    if (url.includes("/api/backtest/jobs") && method === "POST") {
      // 故意返回 500：保持弹窗打开，只验证提交载荷。
      return Promise.resolve(jsonResponse({ detail: "test-only" }, 500));
    }
    if (url.includes("/api/backtest/reports/")) {
      const report: BacktestReport = {
        run_id: RUN.run_id,
        config: reportConfig,
        metrics: { total_return_pct: "1.2" },
        signal_stats: {},
      };
      return Promise.resolve(
        jsonResponse({ run_id: RUN.run_id, status: "SUCCEEDED", error: null, report, trades: [] }),
      );
    }
    if (url.includes("/api/backtest/runs/run-1/trades")) {
      return Promise.resolve(jsonResponse({ run_id: RUN.run_id, total: 0, trades: [] }));
    }
    if (url.includes("/api/backtest/runs/run-1/equity")) {
      return Promise.resolve(jsonResponse({ run_id: RUN.run_id, points: [] }));
    }
    if (url.includes("/api/backtest/runs/run-1")) return Promise.resolve(jsonResponse(RUN));
    if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse({ runs: [RUN] }));
    return undefined;
  },
]);

async function mountBacktestRollAdjustView(path: string) {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/backtest", name: "backtest", component: BacktestView },
      { path: "/backtest/:runId", name: "backtest-detail", component: BacktestView, props: true },
    ],
  });
  await router.push(path);
  await router.isReady();
  const wrapper = mount(
    {
      components: { BacktestView, NMessageProvider },
      template: `<n-message-provider><router-view /></n-message-provider>`,
    },
    { global: { plugins: [pinia, router] } },
  );
  wrappers.push(wrapper);
  return { wrapper, router };
}

async function mountCreate(): Promise<ReturnType<typeof mount>> {
  const { wrapper } = await mountBacktestRollAdjustView("/backtest");
  await flushPromises();
  await flushPromises();
  await wrapper.get('[data-testid="backtest-create"]').trigger("click");
  await flushPromises();
  await flushPromises();
  return wrapper;
}

async function mountDetail(): Promise<ReturnType<typeof mount>> {
  const { wrapper } = await mountBacktestRollAdjustView("/backtest/run-1");
  await flushPromises();
  await flushPromises();
  return wrapper;
}

function createPost(): FetchCall | undefined {
  return calls.find((call) => call.method === "POST" && call.url.includes("/api/backtest/jobs"));
}

function rollAdjustSelect(wrapper: ReturnType<typeof mount>) {
  return wrapper
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === "backtest-roll-adjust")!;
}

beforeEach(() => {
  calls = [];
  reportConfig = {};
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(backtestRollAdjustFetch));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("新建回测复权方式（B-5）", () => {
  it("默认按 ratio 提交；选择 difference 后载荷跟随", async () => {
    const wrapper = await mountCreate();
    const select = rollAdjustSelect(wrapper);
    expect(select.props("value")).toBe("ratio");
    // 回测与扫描共用同一套 value/label，避免视图内再维护第二份文案。
    expect(select.props("options")).toEqual(
      ROLL_ADJUST_OPTIONS.map(({ label, value }) => ({ label, value })),
    );

    document
      .querySelector<HTMLButtonElement>('[data-testid="backtest-create-submit"]')!
      .click();
    await flushPromises();
    expect(createPost()?.body).toMatchObject({ roll_adjust: "ratio" });

    // 重新打开弹窗会重置为默认值，再改选 difference 提交。
    calls = [];
    await wrapper.get('[data-testid="backtest-create"]').trigger("click");
    await flushPromises();
    rollAdjustSelect(wrapper).vm.$emit("update:value", "difference");
    await flushPromises();
    document
      .querySelector<HTMLButtonElement>('[data-testid="backtest-create-submit"]')!
      .click();
    await flushPromises();
    expect(createPost()?.body).toMatchObject({ roll_adjust: "difference" });
  });
});

describe("回测报告复权方式展示（B-5）", () => {
  it("IR 报告 applicable=false：显示不适用，不把请求的 ratio 冒充已生效", async () => {
    reportConfig = {
      strategy_type: "USER",
      kind: "IR",
      roll_adjust: "none",
      roll_adjust_requested: "ratio",
      roll_adjust_applicable: false,
      roll_adjust_reason: "IR_ROLL_ADJUST_UNSUPPORTED",
    };
    const wrapper = await mountDetail();

    const meta = wrapper.get('[data-testid="backtest-meta-roll-adjust"]');
    expect(meta.text()).toBe("复权 IR 用户策略暂未接入后复权");
    expect(meta.text()).not.toContain("比例复权");
  });

  it("未知/缺失 reason 回退通用“当前策略类型不适用”，不直出后端编码", async () => {
    reportConfig = {
      strategy_type: "USER",
      kind: "IR",
      roll_adjust: "none",
      roll_adjust_requested: "ratio",
      roll_adjust_applicable: false,
      roll_adjust_reason: "FUTURE_REASON",
    };
    const unknown = await mountDetail();
    expect(unknown.get('[data-testid="backtest-meta-roll-adjust"]').text()).toBe(
      "复权 当前策略类型不适用",
    );

    reportConfig = {
      strategy_type: "USER",
      kind: "IR",
      roll_adjust: "none",
      roll_adjust_requested: "ratio",
      roll_adjust_applicable: false,
      roll_adjust_reason: null,
    };
    const missing = await mountDetail();
    expect(missing.get('[data-testid="backtest-meta-roll-adjust"]').text()).toBe(
      "复权 当前策略类型不适用",
    );
  });

  it("普通报告展示实际生效口径；历史报告缺字段显示历史任务未记录", async () => {
    reportConfig = {
      strategy_type: "USER",
      roll_adjust: "difference",
      roll_adjust_requested: "difference",
      roll_adjust_applicable: true,
    };
    const applied = await mountDetail();
    expect(applied.get('[data-testid="backtest-meta-roll-adjust"]').text()).toBe(
      "复权 价差复权（保点数）",
    );

    reportConfig = { strategy_type: "TREND_ATR" };
    const legacy = await mountDetail();
    expect(legacy.get('[data-testid="backtest-meta-roll-adjust"]').text()).toBe(
      "复权 历史任务未记录",
    );
  });
});
