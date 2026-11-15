/** R-11.3 回测日期范围（组件级定向测试）。
 *
 *  覆盖：
 *  - lib 纯函数：后端 ISO datetime → 本地完整日期 YYYY-MM-DD、缺失 `--`、区间文案；
 *  - 新建弹窗选择起止日期后，POST /api/backtest/jobs 携带 start_date/end_date；
 *  - 开始晚于结束时阻止提交并给出中文提示，不发出创建请求。
 *
 *  NDatePicker 依赖浮层/ResizeObserver，这里直接通过组件 emit 驱动
 *  `update:formatted-value`（与 backtest_strategy_race 的 NSelect mock 方式一致）。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NDatePicker, NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  formatRunDate,
  formatRunRange,
  validateDateRange,
} from "../src/lib/backtest_display";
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

let calls: FetchCall[] = [];
let wrappers: ReturnType<typeof mount>[] = [];

function fetchStub(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  const method = init?.method ?? "GET";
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
    // 故意返回 500：保持弹窗打开，只验证提交载荷/校验拦截。
    return Promise.resolve(jsonResponse({ detail: "test-only" }, 500));
  }
  if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse({ runs: [] }));
  return Promise.resolve(jsonResponse({}));
}

function datePicker(wrapper: ReturnType<typeof mount>, testId: string) {
  return wrapper
    .findAllComponents(NDatePicker)
    .find((item) => item.attributes("data-testid") === testId)!;
}

async function mountCreate(): Promise<ReturnType<typeof mount>> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/backtest", component: { template: "<div />" } },
      { path: "/backtest/:runId", component: { template: "<div />" } },
    ],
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

function submitButton(): HTMLButtonElement {
  // NModal 内容 teleport 到 body。
  const button = document.querySelector<HTMLButtonElement>('[data-testid="backtest-create-submit"]');
  expect(button).not.toBeNull();
  return button!;
}

function createPost(): FetchCall | undefined {
  return calls.find((call) => call.method === "POST" && call.url.includes("/api/backtest/jobs"));
}

beforeEach(() => {
  calls = [];
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("回测日期区间纯函数", () => {
  it("后端 ISO datetime → 本地完整日期；缺失/空串 → --", () => {
    expect(formatRunDate("2026-01-05T00:00:00")).toBe("2026-01-05");
    expect(formatRunDate("2026-01-05T14:30:00")).toBe("2026-01-05");
    expect(formatRunDate(null)).toBe("--");
    expect(formatRunDate("")).toBe("--");
  });

  it("区间文案：双端/单端/缺失", () => {
    expect(formatRunRange("2026-01-01T00:00:00", "2026-03-31T00:00:00")).toBe(
      "2026-01-01 ~ 2026-03-31",
    );
    expect(formatRunRange("2026-01-01", null)).toBe("2026-01-01 起");
    expect(formatRunRange(null, "2026-03-31")).toBe("2026-03-31 前");
    expect(formatRunRange(null, null)).toBe("--");
  });

  it("开始晚于结束返回中文提示；正序/留空放行", () => {
    expect(validateDateRange("2026-02-01", "2026-01-01")).toBe("开始日期不能晚于结束日期");
    expect(validateDateRange("2026-01-01", "2026-02-01")).toBeNull();
    expect(validateDateRange("2026-02-01", null)).toBeNull();
    expect(validateDateRange(null, null)).toBeNull();
  });
});

describe("新建回测日期范围", () => {
  it("选择起止日期后提交，请求携带 start_date/end_date（YYYY-MM-DD）", async () => {
    const wrapper = await mountCreate();

    datePicker(wrapper, "backtest-start-date").vm.$emit("update:formatted-value", "2026-01-01");
    await flushPromises();
    datePicker(wrapper, "backtest-end-date").vm.$emit("update:formatted-value", "2026-03-31");
    await flushPromises();
    expect(wrapper.find('[data-testid="backtest-date-error"]').exists()).toBe(false);

    submitButton().click();
    await flushPromises();

    expect(createPost()?.body).toMatchObject({
      symbols: ["rb"],
      start_date: "2026-01-01",
      end_date: "2026-03-31",
    });
  });

  it("开始晚于结束：阻止提交并显示中文提示，不发创建请求", async () => {
    const wrapper = await mountCreate();

    datePicker(wrapper, "backtest-start-date").vm.$emit("update:formatted-value", "2026-04-01");
    await flushPromises();
    datePicker(wrapper, "backtest-end-date").vm.$emit("update:formatted-value", "2026-03-31");
    await flushPromises();

    // NModal teleport 到 body，wrapper 只包含组件根内节点。
    expect(
      document.querySelector('[data-testid="backtest-date-error"]')?.textContent,
    ).toContain("开始日期不能晚于结束日期");
    submitButton().click();
    await flushPromises();

    expect(createPost()).toBeUndefined();
    expect(
      document.querySelector('[data-testid="backtest-create-error"]')?.textContent,
    ).toContain("开始日期不能晚于结束日期");
  });

  it("不填日期时仍显式发送 null（沿用全部历史）", async () => {
    await mountCreate();
    submitButton().click();
    await flushPromises();

    expect(createPost()?.body).toMatchObject({ start_date: null, end_date: null });
  });
});
