/** F-101 回测新建弹窗策略快速切换竞态（组件级定向测试）。
 *
 *  场景：用户先选策略 A，A 的详情请求在途时又改选 B；随后 A 的迟到响应返回。
 *  期望：
 *    - A 的迟到详情/版本不得覆盖已切到 B 的选择（version 仍为 B 的最新版本）；
 *    - 提交时 payload 的 strategy_id 与 strategy_version 均属于 B。
 *
 *  覆盖 BacktestView.vue `onStrategyChange` 的 `_strategyDetailSeq` +
 *  `createForm.strategyId !== strategyId` 双校验（:906-926）。
 *  Naive UI 依赖 ResizeObserver，jsdom 需补桩；交互走组件 props/emit，与
 *  tests/accounts_view.spec.ts 的 NSelect mock 方式一致。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider, NSelect } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "../src/stores/auth";
import BacktestView from "../src/views/BacktestView.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

type FetchCall = { url: string; method: string; body: unknown };

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const STRATEGY_A = {
  id: 1,
  strategy_id: "strat-a",
  name: "策略 A",
  type: "user",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
};
const STRATEGY_B = {
  id: 2,
  strategy_id: "strat-b",
  name: "策略 B",
  type: "user",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
};

function strategyDetail(strategyId: string, version: number) {
  return {
    ...(strategyId === "strat-a" ? STRATEGY_A : STRATEGY_B),
    code: "class S: pass",
    params_schema: {},
    current_version: version,
    versions: [
      {
        version,
        params: {},
        code: "class S: pass",
        code_hash: null,
        params_schema: {},
        changelog: "",
        created_at: "2026-11-13T00:00:00",
      },
    ],
  };
}

const INSTRUMENTS = {
  instruments: [
    {
      symbol: "rb",
      name: "螺纹钢",
      exchange: "SHFE",
      multiplier: "10",
      tick_size: "1",
      liquidity_tier: "HIGH",
      last_close: 3500,
      prev_close: 3480,
      change_pct: 0.5,
    },
  ],
};

let calls: FetchCall[] = [];
let resolveDetailA: ((response: Response) => void) | null = null;

function fetchStub(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  const method = init?.method ?? "GET";
  calls.push({
    url,
    method,
    body: init?.body ? JSON.parse(String(init.body)) : null,
  });

  if (url.includes("/api/strategies/strat-a")) {
    // A 的详情故意挂起，模拟迟到响应。
    return new Promise<Response>((resolve) => {
      resolveDetailA = resolve;
    });
  }
  if (url.includes("/api/strategies/strat-b")) {
    return Promise.resolve(jsonResponse(strategyDetail("strat-b", 7)));
  }
  if (url.includes("/api/strategies")) {
    return Promise.resolve(jsonResponse({ strategies: [STRATEGY_A, STRATEGY_B] }));
  }
  if (url.includes("/api/market/instruments")) {
    return Promise.resolve(jsonResponse(INSTRUMENTS));
  }
  if (url.includes("/api/backtest/jobs") && method === "POST") {
    // 故意返回 500：保持弹窗打开（不触发刷新/详情渲染），只验证提交载荷。
    // 本用例只关心“提交时携带的是 B 的 id/version”，与提交结果无关。
    return Promise.resolve(jsonResponse({ detail: "test-only" }, 500));
  }
  if (url.includes("/api/reports/")) {
    return Promise.resolve(
      jsonResponse({
        run_id: "run-new",
        status: "SUCCEEDED",
        error: null,
        report: { run_id: "run-new", config: {}, metrics: {}, signal_stats: {} },
        trades: [],
      }),
    );
  }
  if (url.includes("/trades")) {
    return Promise.resolve(jsonResponse({ run_id: "run-new", total: 0, trades: [] }));
  }
  if (url.includes("/equity")) {
    return Promise.resolve(jsonResponse({ run_id: "run-new", points: [] }));
  }
  if (url.includes("/api/backtest/runs/")) {
    return Promise.resolve(
      jsonResponse({
        run_id: "run-new",
        owner_id: 1,
        strategy_id: "strat-b",
        strategy_name: "策略 B",
        param_version: 7,
        universe: ["rb"],
        interval_minutes: 1440,
        status: "SUCCEEDED",
        progress: 100,
        retry_count: 0,
        error: null,
        created_at: "2026-11-13T00:00:00",
        started_at: null,
        finished_at: null,
      }),
    );
  }
  if (url.includes("/api/backtest/runs")) {
    return Promise.resolve(jsonResponse({ runs: [] }));
  }
  return Promise.resolve(jsonResponse({}));
}

let wrappers: ReturnType<typeof mount>[] = [];

function selectByTestId(wrapper: ReturnType<typeof mount>, testId: string) {
  return wrapper
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === testId)!;
}

async function mountView() {
  const pinia = createPinia();
  setActivePinia(pinia);
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role: "user" };
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/backtest", component: { template: "<div />" } }],
  });
  await router.push("/backtest");
  const wrapper = mount(
    {
      components: { BacktestView, NMessageProvider },
      template: `<n-message-provider><BacktestView /></n-message-provider>`,
    },
    { global: { plugins: [pinia, router] } },
  );
  wrappers.push(wrapper);
  await flushPromises();
  await flushPromises();
  await wrapper.get('[data-testid="backtest-create"]').trigger("click");
  await flushPromises();
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  calls = [];
  resolveDetailA = null;
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("BacktestView 策略快速切换竞态（F-101）", () => {
  it("A 的迟到详情不覆盖已切到 B 的版本选择，提交载荷 strategy_id/version 均属 B", async () => {
    const wrapper = await mountView();
    const strategySelect = selectByTestId(wrapper, "backtest-strategy-select");

    // 选 A：详情请求挂起。
    strategySelect.vm.$emit("update:value", "strat-a");
    await flushPromises();
    expect(resolveDetailA).not.toBeNull();

    // 在 A 在途时切到 B：B 立即返回最新版本 7。
    strategySelect.vm.$emit("update:value", "strat-b");
    await flushPromises();
    expect(strategySelect.props("value")).toBe("strat-b");
    expect(selectByTestId(wrapper, "backtest-version-select").props("value")).toBe(7);

    // A 的迟到响应返回（版本 3）：不得覆盖 B。
    resolveDetailA!(jsonResponse(strategyDetail("strat-a", 3)));
    await flushPromises();
    expect(strategySelect.props("value")).toBe("strat-b");
    expect(selectByTestId(wrapper, "backtest-version-select").props("value")).toBe(7);

    // 提交：载荷必须全部属于 B。
    // NModal 内容 teleport 到 body，DOM 查询需走 document（VTU wrapper 只含组件根内节点）。
    const submit = document.querySelector<HTMLButtonElement>('[data-testid="backtest-create-submit"]');
    expect(submit).not.toBeNull();
    submit!.click();
    await flushPromises();
    const create = calls.find((call) => call.method === "POST" && call.url.includes("/api/backtest/jobs"));
    expect(create?.body).toMatchObject({
      strategy_id: "strat-b",
      strategy_version: 7,
      symbols: ["rb"],
    });

    await flushPromises();
  });
});
