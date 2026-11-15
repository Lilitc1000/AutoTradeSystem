/** R-24/R-22 回测新建只使用用户策略（组件级定向测试）。
 *
 *  覆盖：
 *  - 策略下拉不再提供「内置趋势策略（TREND_ATR）」；
 *  - 打开弹窗默认选中本人默认副本（`source_template_key`），并加载其最新版本；
 *  - 无用户策略时显示提示且提交按钮禁用。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider, NSelect } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "../src/stores/auth";
import type { StrategyBrief } from "../src/api/strategies";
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

const SEEDED = {
  id: 1,
  strategy_id: "strat-default",
  name: "默认趋势策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-15T00:00:00",
  current_version: 3,
  source_template_key: "DEFAULT_TREND_ATR",
};

const CUSTOM = {
  id: 2,
  strategy_id: "strat-custom",
  name: "自定义策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-15T00:00:00",
  current_version: 1,
  source_template_key: null,
};

function detail(item: StrategyBrief, version: number) {
  return {
    ...item,
    code: "class S: pass",
    params_schema: {},
    versions: [
      {
        version,
        params: {},
        code: "class S: pass",
        code_hash: null,
        params_schema: {},
        changelog: "",
        created_at: "2026-11-15T00:00:00",
      },
    ],
  };
}

let strategies: unknown[] = [];
let wrappers: ReturnType<typeof mount>[] = [];

function fetchStub(input: RequestInfo | URL): Promise<Response> {
  const url = String(input);
  if (url.includes("/api/strategies/strat-default")) {
    return Promise.resolve(jsonResponse(detail(SEEDED, 3)));
  }
  if (url.includes("/api/strategies/strat-custom")) {
    return Promise.resolve(jsonResponse(detail(CUSTOM, 1)));
  }
  if (url.includes("/api/strategies")) return Promise.resolve(jsonResponse({ strategies }));
  if (url.includes("/api/market/instruments")) return Promise.resolve(jsonResponse(INSTRUMENTS));
  if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse({ runs: [] }));
  return Promise.resolve(jsonResponse({}));
}

function selectByTestId(wrapper: ReturnType<typeof mount>, testId: string) {
  return wrapper
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === testId)!;
}

async function mountCreate(): Promise<ReturnType<typeof mount>> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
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
  strategies = [];
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("回测新建策略来源（R-24）", () => {
  it("默认选中默认副本、加载其最新版本，下拉无内置趋势策略", async () => {
    strategies = [CUSTOM, SEEDED];
    const wrapper = await mountCreate();

    const strategySelect = selectByTestId(wrapper, "backtest-strategy-select");
    expect(strategySelect.props("value")).toBe("strat-default");
    expect(selectByTestId(wrapper, "backtest-version-select").props("value")).toBe(3);

    const optionLabels = (strategySelect.props("options") as { label: string }[]).map(
      (item) => item.label,
    );
    expect(optionLabels.some((label) => label.includes("内置趋势策略"))).toBe(false);
    expect(optionLabels.some((label) => label.includes("默认"))).toBe(true);
  });

  it("无用户策略时提示先创建，提交按钮禁用", async () => {
    strategies = [];
    await mountCreate();

    expect(document.querySelector('[data-testid="backtest-no-strategy"]')?.textContent).toContain(
      "请先到「策略库」新建策略",
    );
    const submit = document.querySelector<HTMLButtonElement>(
      '[data-testid="backtest-create-submit"]',
    );
    expect(submit?.disabled).toBe(true);
  });
});
