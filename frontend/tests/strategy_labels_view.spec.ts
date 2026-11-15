/** 策略页用户可见文案（U-12/U-13/U-14）：列表状态/类型与创建成功提示一律中文。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import StrategiesView from "../src/views/StrategiesView.vue";
import StrategyDetailView from "../src/views/StrategyDetailView.vue";
import { useAuthStore } from "../src/stores/auth";
import type { StrategyBrief, StrategyDetail, StrategyInstance } from "../src/api/strategies";

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useRoute: () => ({ params: { strategyId: "strat-1" } }),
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

const BRIEF: StrategyBrief = {
  id: 1,
  strategy_id: "strat-1",
  name: "测试策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
  current_version: 1,
  instance_summary: { total: 1, running: 0, mixed: false, status: "stopped" },
};

const DETAIL: StrategyDetail = {
  ...BRIEF,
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
  risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
  risk_source: "version",
  risk_editable: true,
};

const INSTANCE: StrategyInstance = {
  instance_id: "inst-1",
  strategy_pk: 1,
  strategy_version_pk: 1,
  param_version: 1,
  account_id: null,
  execution_environment: null,
  bound_at: null,
  status: "STOPPED",
  subscriptions: [{ symbol: "rb", interval: "15m" }],
  capital_slice: "1000000",
  slice_peak: "0",
  daily_pnl: "0",
  state: {},
  last_bar_ts: null,
  last_heartbeat_at: null,
  last_error: null,
  created_at: "2026-11-13T00:00:00",
  updated_at: "2026-11-13T00:00:00",
};

let created = false;
/** 日志请求实现（默认立即返回空日志）；取消用例用于模拟挂起。 */
let logsImpl: ((init?: RequestInit) => Promise<Response>) | null = null;

/** 模拟“日志请求无响应”：只由 AbortSignal 中断。 */
function hangingFetch(init?: RequestInit): Promise<Response> {
  return new Promise((_resolve, reject) => {
    const signal = init?.signal;
    if (!signal) return;
    const abort = () => reject(new DOMException("Aborted", "AbortError"));
    if (signal.aborted) abort();
    else signal.addEventListener("abort", abort, { once: true });
  });
}

function fetchStub(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  const method = init?.method ?? "GET";
  if (url.includes("/logs")) {
    return logsImpl ? logsImpl(init) : Promise.resolve(jsonResponse({ logs: [] }));
  }
  if (url.includes("/api/accounts")) return Promise.resolve(jsonResponse({ accounts: [] }));
  if (url.includes("/api/strategies/instances")) {
    return Promise.resolve(jsonResponse({ instances: [INSTANCE] }));
  }
  if (url.includes("/api/strategies/templates")) {
    return Promise.resolve(
      jsonResponse({
        templates: [
          {
            id: "DEFAULT_TREND_ATR",
            name: "常用趋势策略",
            description: "默认趋势模板",
            params_schema: { fast: { type: "int", default: 10, label: "快线周期" } },
            default_params: { fast: 10 },
          },
        ],
      }),
    );
  }
  if (method === "POST" && /\/api\/strategies$/.test(url)) {
    created = true;
    return Promise.resolve(jsonResponse({ ...DETAIL, strategy_id: "strat-new" }));
  }
  if (url.includes("/api/strategies/strat-1")) return Promise.resolve(jsonResponse(DETAIL));
  if (url.includes("/api/strategies")) {
    return Promise.resolve(jsonResponse({ strategies: [BRIEF] }));
  }
  return Promise.resolve(jsonResponse({}));
}

type Wrapper = ReturnType<typeof mount>;
let wrappers: Wrapper[] = [];

function mountWithProvider(component: unknown): Wrapper {
  const pinia = createPinia();
  setActivePinia(pinia);
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role: "user" };
  const wrapper = mount(
    {
      components: { View: component as never, NMessageProvider },
      template: `<n-message-provider><View /></n-message-provider>`,
    },
    { attachTo: document.body, global: { plugins: [pinia] } },
  );
  wrappers.push(wrapper);
  return wrapper;
}

function buttonByText(root: ParentNode, text: string): HTMLButtonElement {
  const found = Array.from(root.querySelectorAll<HTMLButtonElement>("button")).find(
    (button) => (button.textContent ?? "").trim() === text,
  );
  if (!found) throw new Error(`未找到按钮：${text}`);
  return found;
}

function bodyText(): string {
  return document.body.textContent ?? "";
}

beforeEach(() => {
  created = false;
  logsImpl = null;
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("策略日志取消（U-07）", () => {
  it("日志加载中可取消：中断请求、关闭取消入口、不显示错误", async () => {
    const signals: AbortSignal[] = [];
    logsImpl = (init) => {
      if (init?.signal) signals.push(init.signal);
      return hangingFetch(init);
    };

    mountWithProvider(StrategyDetailView);
    await flushPromises();
    await flushPromises();

    const tab = Array.from(document.querySelectorAll<HTMLElement>(".n-tabs-tab")).find((item) =>
      (item.textContent ?? "").includes("运行实例"),
    );
    tab!.click();
    await flushPromises();

    buttonByText(document.querySelector(".instance-row")!, "日志").click();
    await flushPromises();

    const cancel = document.querySelector<HTMLButtonElement>('[data-testid="logs-cancel"]');
    expect(cancel).not.toBeNull();
    cancel!.click();
    await flushPromises();
    await flushPromises();

    expect(signals[0]?.aborted).toBe(true);
    expect(document.querySelector('[data-testid="logs-cancel"]')).toBeNull();
    expect(document.querySelector('[data-testid="logs-error"]')).toBeNull();
  });
});

describe("策略页用户文案（U-12/U-13/U-14）", () => {
  it("列表：类型 USER 与状态 STOPPED 都渲染为中文，不暴露枚举", async () => {
    const wrapper = mountWithProvider(StrategiesView);
    await flushPromises();
    await flushPromises();

    expect(wrapper.text()).toContain("测试策略");
    expect(wrapper.text()).toContain("用户策略");
    expect(wrapper.text()).toContain("已停止");
    expect(wrapper.text()).not.toContain("USER");
    expect(wrapper.text()).not.toContain("STOPPED");
  });

  it("创建成功提示用中文语义，不含 STOPPED 枚举（U-13）", async () => {
    mountWithProvider(StrategiesView);
    await flushPromises();
    await flushPromises();

    buttonByText(document.body, "新建策略").click();
    await flushPromises();

    const nameItem = Array.from(
      document.querySelectorAll<HTMLElement>(".n-modal .n-form-item"),
    ).find((item) => (item.textContent ?? "").includes("策略名称"));
    const nameInput = nameItem?.querySelector<HTMLInputElement>("input") ?? null;
    expect(nameInput).not.toBeNull();
    nameInput!.value = "文案测试策略";
    nameInput!.dispatchEvent(new Event("input", { bubbles: true }));
    await flushPromises();

    buttonByText(document.querySelector(".n-modal")!, "创建").click();
    await flushPromises();
    await flushPromises();

    expect(created).toBe(true);
    const text = bodyText();
    expect(text).toContain("策略已创建，版本 1 已冻结");
    expect(text).not.toContain("STOPPED");
  });

  it("详情：运行实例 STOPPED 显示「已停止」（U-12）", async () => {
    mountWithProvider(StrategyDetailView);
    await flushPromises();
    await flushPromises();

    const tab = Array.from(document.querySelectorAll<HTMLElement>(".n-tabs-tab")).find((item) =>
      (item.textContent ?? "").includes("运行实例"),
    );
    expect(tab).toBeDefined();
    tab!.click();
    await flushPromises();

    expect(bodyText()).toContain("共 1 个实例");
    expect(bodyText()).toContain("已停止");
    expect(bodyText()).not.toContain("STOPPED");
  });
});
