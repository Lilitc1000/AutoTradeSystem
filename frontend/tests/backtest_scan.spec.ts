/** F-28 参数扫描入口的角色可见性：扫描按钮仅 admin 渲染（v-if=isAdmin），
 *  普通用户即使选中内置策略任务也不显示；后端仍以 403 兜底（F-60 注释已对齐）。
 *
 *  只覆盖入口渲染；真实权限与扫描执行由后端/E2E 覆盖。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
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

/** 模拟“扫描仍在计算”：只由 AbortSignal 中断。 */
function hangingFetch(init?: RequestInit): Promise<Response> {
  return new Promise((_resolve, reject) => {
    const signal = init?.signal;
    if (!signal) return;
    const abort = () => reject(new DOMException("Aborted", "AbortError"));
    if (signal.aborted) abort();
    else signal.addEventListener("abort", abort, { once: true });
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
  start_date: null,
  end_date: null,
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

interface MountOptions {
  /** 参数扫描请求实现（默认立即返回空结果）；测试用于模拟长请求挂起。 */
  scan?: (init?: RequestInit) => Promise<Response>;
}

async function mountView(role: "admin" | "user", options: MountOptions = {}) {
  const pinia = createPinia();
  setActivePinia(pinia);
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role };

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/users")) return Promise.resolve(jsonResponse({ users: [] }));
      if (url.includes("/api/backtest/scan")) {
        return options.scan
          ? options.scan(init)
          : Promise.resolve(jsonResponse({ grid: {}, results: [] }));
      }
      if (url.includes("/reports/")) {
        return Promise.resolve(jsonResponse({ run_id: "run-1", status: "SUCCEEDED", error: null, report: REPORT, trades: [] }));
      }
      if (url.includes("/trades")) return Promise.resolve(jsonResponse({ run_id: "run-1", total: 0, trades: [] }));
      if (url.includes("/equity")) return Promise.resolve(jsonResponse({ run_id: "run-1", points: [] }));
      if (url.includes("/api/backtest/runs/")) return Promise.resolve(jsonResponse(RUN));
      if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse({ runs: [RUN] }));
      return Promise.resolve(jsonResponse({}));
    }),
  );

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/backtest", component: { template: "<div />" } }],
  });
  await router.push("/backtest");
  const wrapper = mount(
    {
      components: { BacktestView, NMessageProvider },
      template: `<n-message-provider><BacktestView run-id="run-1" /></n-message-provider>`,
    },
    { global: { plugins: [pinia, router] } },
  );
  wrappers.push(wrapper);
  await flushPromises();
  await flushPromises();

  // run-id 由路由 props 注入（/backtest/:runId），详情与扫描入口直接渲染。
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

  it("扫描中可取消等待：中断长请求并退出 loading（U-07）", async () => {
    const signals: AbortSignal[] = [];
    const wrapper = await mountView("admin", {
      scan: (init) => {
        if (init?.signal) signals.push(init.signal);
        return hangingFetch(init);
      },
    });

    await wrapper.get('[data-testid="backtest-scan"]').trigger("click");
    await flushPromises();

    const submit = document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-submit"]');
    expect(submit).not.toBeNull();
    submit!.click();
    await flushPromises();
    await flushPromises();

    const cancel = document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-cancel"]');
    expect(cancel).not.toBeNull();
    cancel!.click();
    await flushPromises();
    await flushPromises();

    expect(signals[0]?.aborted).toBe(true);
    expect(document.querySelector('[data-testid="backtest-scan-cancel"]')).toBeNull();
    // 取消不是失败：不把取消误渲染成扫描失败。
    expect(document.querySelector(".page-alert")).toBeNull();
  });
});
