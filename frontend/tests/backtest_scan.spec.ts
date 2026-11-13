/** F-28 参数扫描入口的角色可见性：扫描按钮仅 admin 渲染（v-if=isAdmin），
 *  普通用户即使选中内置策略任务也不显示；后端仍以 403 兜底（F-60 注释已对齐）。
 *
 *  只覆盖入口渲染；真实权限与扫描执行由后端/E2E 覆盖。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BacktestReport, BacktestRunSummary } from "../src/api/backtest";
import { useAuthStore } from "../src/stores/auth";
import BacktestView from "../src/views/BacktestView.vue";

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

const RUN: BacktestRunSummary = {
  run_id: "run-1",
  owner_id: 1,
  strategy_id: "TREND_ATR",
  strategy_name: null,
  param_version: 1,
  universe: ["rb"],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-11-13T02:00:00",
  started_at: "2026-11-13T02:00:00",
  finished_at: "2026-11-13T02:05:00",
};

const REPORT: BacktestReport = {
  run_id: "run-1",
  config: { strategy_type: "TREND_ATR" },
  metrics: {},
  signal_stats: {},
};

let wrappers: ReturnType<typeof mount>[] = [];

async function mountView(role: "admin" | "user") {
  const pinia = createPinia();
  setActivePinia(pinia);
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role };

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/users")) return jsonResponse({ users: [] });
      if (url.includes("/reports/")) {
        return jsonResponse({ run_id: "run-1", status: "SUCCEEDED", error: null, report: REPORT, trades: [] });
      }
      if (url.includes("/trades")) return jsonResponse({ run_id: "run-1", total: 0, trades: [] });
      if (url.includes("/equity")) return jsonResponse({ run_id: "run-1", points: [] });
      if (url.includes("/api/backtest/runs/")) return jsonResponse(RUN);
      if (url.includes("/api/backtest/runs")) return jsonResponse({ runs: [RUN] });
      return jsonResponse({});
    }),
  );

  const wrapper = mount(
    {
      components: { BacktestView, NMessageProvider },
      template: `<n-message-provider><BacktestView /></n-message-provider>`,
    },
    { global: { plugins: [pinia] } },
  );
  wrappers.push(wrapper);
  await flushPromises();
  await flushPromises();

  // 选中内置策略任务，让详情区渲染；扫描入口的显示条件才可被验证。
  const row = wrapper.get('[data-testid="backtest-run-row"]');
  await row.trigger("click");
  await flushPromises();
  await flushPromises();
  return wrapper;
}

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("BacktestView 参数扫描入口（F-28）", () => {
  it("admin 选中内置策略任务时显示参数扫描按钮", async () => {
    const wrapper = await mountView("admin");
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(true);
  });

  it("普通用户选中同一任务时不渲染扫描按钮，也不显示 admin 范围筛选", async () => {
    const wrapper = await mountView("user");
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="backtest-scope"]').exists()).toBe(false);
  });
});
