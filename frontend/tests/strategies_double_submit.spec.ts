/** F-102 策略/版本/实例重复提交（双击只发一次）— 组件级定向测试。
 *
 *  覆盖：
 *    - StrategiesView `submitCreate` 的 `createBusy` 前置锁（创建策略）；
 *    - StrategyDetailView `saveVersion` 的 `busy` 前置锁（保存新版本）；
 *    - StrategyDetailView `submitInstance` 的 `instanceBusy` 前置锁（新建实例）。
 *
 *  做法：第一次点击后 POST 挂起（模拟在途），同一 tick 再点一次；断言对应
 *  POST 只发出 1 次。NModal 内容 teleport 到 body，按钮/输入需用 document
 *  查询；Naive UI 依赖 ResizeObserver，jsdom 需补桩。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { StrategyDetail } from "../src/api/strategies";
import { useAuthStore } from "../src/stores/auth";
import StrategiesView from "../src/views/StrategiesView.vue";
import StrategyDetailView from "../src/views/StrategyDetailView.vue";

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useRoute: () => ({ params: { strategyId: "strat-1" } }),
}));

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

const DETAIL: StrategyDetail = {
  id: 1,
  strategy_id: "strat-1",
  owner_id: 1,
  owner_username: "e2e",
  name: "测试策略",
  type: "user",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
  current_version: 1,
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

let calls: FetchCall[] = [];
let pendingPost: Array<(response: Response) => void> = [];

function fetchStub(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  const method = init?.method ?? "GET";
  calls.push({
    url,
    method,
    body: init?.body ? JSON.parse(String(init.body)) : null,
  });

  if (method === "POST") {
    // 所有写请求挂起，模拟在途；由用例结束前 resolve。
    return new Promise<Response>((resolve) => {
      pendingPost.push(resolve);
    });
  }
  if (url.includes("/api/accounts")) return Promise.resolve(jsonResponse({ accounts: [] }));
  if (url.includes("/api/strategies/instances")) {
    return Promise.resolve(jsonResponse({ instances: [] }));
  }
  if (url.includes("/api/strategies/templates")) {
    return Promise.resolve(
      jsonResponse({
        templates: [
          {
            id: "DEFAULT_TREND_ATR",
            name: "常用趋势策略",
            description: "默认模板",
            params_schema: {},
            default_params: {},
          },
        ],
      }),
    );
  }
  if (url.includes("/api/strategies/strat-1")) {
    return Promise.resolve(jsonResponse(DETAIL));
  }
  if (url.includes("/api/strategies")) {
    return Promise.resolve(jsonResponse({ strategies: [] }));
  }
  return Promise.resolve(jsonResponse({}));
}

let wrappers: ReturnType<typeof mount>[] = [];

function mountWithProvider(component: unknown) {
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

/** 按可见文本找按钮（只匹配当前 document 中未卸载的节点）。 */
function buttonByText(text: string): HTMLButtonElement {
  const buttons = Array.from(document.querySelectorAll<HTMLButtonElement>("button"));
  const found = buttons.find((button) => (button.textContent ?? "").trim() === text);
  if (!found) throw new Error(`未找到按钮：${text}`);
  return found;
}

function modalButtonByText(text: string): HTMLButtonElement {
  const buttons = Array.from(document.querySelectorAll<HTMLButtonElement>(".n-modal button"));
  const found = buttons.find((button) => (button.textContent ?? "").trim() === text);
  if (!found) throw new Error(`未找到弹窗按钮：${text}`);
  return found;
}

/** 双击：同一 tick 连续两次 dispatch（VTU trigger 会 await nextTick，会漏掉第二次）。 */
function doubleClick(button: HTMLButtonElement): void {
  button.click();
  button.click();
}

function postCalls(path: string): FetchCall[] {
  return calls.filter((call) => call.method === "POST" && call.url.includes(path));
}

beforeEach(() => {
  calls = [];
  pendingPost = [];
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  for (const resolve of pendingPost) resolve(jsonResponse({ ok: true }));
  pendingPost = [];
  vi.unstubAllGlobals();
});

describe("F-102 双击/双开只提交一次", () => {
  it("StrategiesView：双击“创建”只发一次创建策略请求", async () => {
    mountWithProvider(StrategiesView);
    await flushPromises();
    await flushPromises();

    buttonByText("新建策略").click();
    await flushPromises();

    // 新建策略弹窗：填写名称（常用模板与品种有默认值）。
    const nameItem = Array.from(
      document.querySelectorAll<HTMLElement>(".n-modal .n-form-item"),
    ).find((item) => (item.textContent ?? "").includes("策略名称"));
    const nameInput = nameItem?.querySelector<HTMLInputElement>("input") ?? null;
    expect(nameInput).not.toBeNull();
    nameInput!.value = "双击测试策略";
    nameInput!.dispatchEvent(new Event("input", { bubbles: true }));
    await flushPromises();

    doubleClick(modalButtonByText("创建"));
    await flushPromises();

    expect(postCalls("/api/strategies")).toHaveLength(1);
    expect(postCalls("/api/strategies")[0].body).toMatchObject({ name: "双击测试策略" });
  });

  it("StrategyDetailView：双击“保存新版本”只发一次创建版本请求", async () => {
    mountWithProvider(StrategyDetailView);
    await flushPromises();
    await flushPromises();

    doubleClick(buttonByText("保存新版本"));
    await flushPromises();

    expect(postCalls("/api/strategies/strat-1/versions")).toHaveLength(1);
  });

  it("StrategyDetailView：双击弹窗内“创建实例”只发一次建实例请求", async () => {
    mountWithProvider(StrategyDetailView);
    await flushPromises();
    await flushPromises();

    buttonByText("新建实例").click();
    await flushPromises();

    doubleClick(modalButtonByText("创建实例"));
    await flushPromises();

    expect(postCalls("/api/strategies/strat-1/instances")).toHaveLength(1);
  });
});
