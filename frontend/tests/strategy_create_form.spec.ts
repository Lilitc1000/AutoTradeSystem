/** R-24 新建策略双入口（组件级定向测试）。
 *
 *  覆盖：
 *  - 常用策略：只显示模板选择 + label 参数表单，无 textarea/JSON、不显示内部 key；
 *  - 自定义策略：CodeMirror 编辑器 + 结构化参数定义行，同样无 JSON 文本域；
 *  - 参数定义缺显示名称时给中文提示；
 *  - R-22 默认副本在列表标「默认」，仍按普通用户策略展示；
 *  - `defaultStrategyId` 优先默认副本。
 *
 *  CodeMirror 依赖真实布局，测试用 stub 替换，只断言双入口与 DOM 中无 JSON 输入。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import StrategiesView from "../src/views/StrategiesView.vue";
import { useAuthStore } from "../src/stores/auth";
import { defaultStrategyId } from "../src/lib/strategy_display";
import type { StrategyBrief, StrategyTemplate } from "../src/api/strategies";

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock("../src/components/CodeEditor.vue", () => ({
  default: {
    name: "CodeEditorStub",
    props: {
      modelValue: { type: String, default: "" },
      readonly: { type: Boolean, default: false },
      height: { type: String, default: "" },
    },
    template: '<div data-testid="code-editor-stub">{{ modelValue }}</div>',
  },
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
  name: "默认趋势策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-15T00:00:00",
  current_version: 1,
  source_template_key: "DEFAULT_TREND_ATR",
};

/** 后端实际字段为 `key`（default_strategies.public_dict）；前端归一化为 id。 */
const TEMPLATE = {
  key: "DEFAULT_TREND_ATR",
  name: "常用趋势策略",
  description: "快慢均线 + ATR 止损",
  params_schema: {
    fast_window: { type: "int", default: 10, label: "快线周期", min: 2, max: 60 },
    mode: { type: "enum", default: "trend", label: "交易模式", options: ["trend", "range"] },
  },
  default_params: { fast_window: 12, mode: "trend" },
} satisfies Omit<StrategyTemplate, "id">;

let wrappers: ReturnType<typeof mount>[] = [];

function fetchStub(input: RequestInfo | URL): Promise<Response> {
  const url = String(input);
  if (url.includes("/api/accounts")) return Promise.resolve(jsonResponse({ accounts: [] }));
  if (url.includes("/api/strategies/instances")) {
    return Promise.resolve(jsonResponse({ instances: [] }));
  }
  if (url.includes("/api/strategies/templates")) {
    return Promise.resolve(jsonResponse({ templates: [TEMPLATE] }));
  }
  if (url.includes("/api/strategies")) {
    return Promise.resolve(jsonResponse({ strategies: [BRIEF] }));
  }
  return Promise.resolve(jsonResponse({}));
}

function mountView(): ReturnType<typeof mount> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  const wrapper = mount(
    {
      components: { StrategiesView, NMessageProvider },
      template: `<n-message-provider><StrategiesView /></n-message-provider>`,
    },
    { attachTo: document.body, global: { plugins: [pinia] } },
  );
  wrappers.push(wrapper);
  return wrapper;
}

function modal(): HTMLElement {
  const element = document.querySelector<HTMLElement>(".n-modal");
  if (!element) throw new Error("新建策略弹窗未打开");
  return element;
}

function clickButton(root: ParentNode, text: string) {
  const button = Array.from(root.querySelectorAll<HTMLButtonElement>("button")).find(
    (item) => (item.textContent ?? "").trim() === text,
  );
  if (!button) throw new Error(`未找到按钮：${text}`);
  button.click();
}

async function openCreate() {
  mountView();
  await flushPromises();
  await flushPromises();
  clickButton(document.body, "新建策略");
  await flushPromises();
  await flushPromises();
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("新建策略双入口（R-24）", () => {
  it("常用策略：模板 + label 参数表单，无 textarea/JSON，不显示内部 key", async () => {
    await openCreate();
    const dialog = modal();

    expect(dialog.textContent).toContain("常用策略");
    expect(dialog.textContent).toContain("自定义策略");
    expect(dialog.querySelector('[data-testid="strategy-template-select"]')).not.toBeNull();
    expect(dialog.querySelector('[data-testid="strategy-param-form"]')).not.toBeNull();
    expect(dialog.textContent).toContain("快线周期");
    expect(dialog.textContent).toContain("交易模式");
    expect(dialog.textContent).not.toContain("fast_window");
    expect(dialog.querySelector("textarea")).toBeNull();
  });

  it("自定义策略：CodeMirror 编辑器 + 参数定义行，无 JSON 文本域", async () => {
    await openCreate();
    const dialog = modal();

    const customTab = Array.from(dialog.querySelectorAll<HTMLElement>(".n-radio-button")).find(
      (item) => (item.textContent ?? "").trim() === "自定义策略",
    );
    expect(customTab).toBeDefined();
    customTab!.click();
    await flushPromises();

    expect(dialog.querySelector('[data-testid="code-editor-stub"]')).not.toBeNull();
    expect(dialog.querySelector('[data-testid="param-schema-editor"]')).not.toBeNull();
    expect(dialog.querySelector("textarea")).toBeNull();
  });

  it("参数定义缺显示名称时给中文提示", async () => {
    await openCreate();
    const dialog = modal();

    const customTab = Array.from(dialog.querySelectorAll<HTMLElement>(".n-radio-button")).find(
      (item) => (item.textContent ?? "").trim() === "自定义策略",
    );
    customTab!.click();
    await flushPromises();

    clickButton(dialog, "添加参数");
    await flushPromises();

    const error = dialog.querySelector('[data-testid="strategy-schema-error"]');
    expect(error?.textContent).toContain("请填写变量名");
  });

  it("默认副本在列表标「默认」，仍显示为用户策略", async () => {
    mountView();
    await flushPromises();
    await flushPromises();

    const tag = document.querySelector('[data-testid="strategy-default-tag"]');
    expect(tag?.textContent).toContain("默认");
    expect(document.body.textContent).toContain("用户策略");
  });
});

describe("回测默认策略选择（R-22）", () => {
  it("优先默认副本，否则第一条用户策略，空列表返回空串", () => {
    expect(defaultStrategyId([BRIEF])).toBe("strat-1");
    const custom: StrategyBrief = {
      ...BRIEF,
      id: 2,
      strategy_id: "strat-2",
      name: "自定义",
      source_template_key: null,
    };
    expect(defaultStrategyId([custom, BRIEF])).toBe("strat-1");
    expect(defaultStrategyId([custom])).toBe("strat-2");
    expect(defaultStrategyId([])).toBe("");
    expect(defaultStrategyId(null)).toBe("");
  });
});
