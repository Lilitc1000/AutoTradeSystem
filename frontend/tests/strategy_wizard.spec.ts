/** 新建策略向导：三步、无 JSON 输入、条件/阶段校验、双击只提交一次。 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import StrategyWizardView from "../src/features/strategy/StrategyWizardView.vue";
import { useAuthStore } from "../src/stores/auth";
import { createFetchStub, jsonResponse } from "./helpers/http";

const push = vi.fn();
vi.mock("vue-router", () => ({
  useRouter: () => ({ push }),
}));

vi.mock("../src/features/strategy/components/CodeEditor.vue", () => ({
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

const INSTRUMENT = {
  symbol: "rb",
  name: "螺纹钢",
  exchange: "SHFE",
  multiplier: "10",
  tick_size: "1",
  liquidity_group: "RETAIL",
  retail_grade: "HIGH",
  retail_grade_label: "高",
  default_selected: true,
  last_close: 3500,
  prev_close: 3480,
  change_pct: 0.57,
  has_minute: true,
};

let postCount = 0;
const requestedUrls: string[] = [];
const createBodies: Record<string, unknown>[] = [];

const strategyWizardFetch = createFetchStub(
  [
    ({ url, method, init }) => {
      if (url.includes("/api/market/instruments")) {
        return Promise.resolve(
          jsonResponse({
            instruments: [INSTRUMENT],
            liquidity_meta: { default_symbols: ["rb"] },
          }),
        );
      }
      if (url.includes("/api/strategies/ir/validate")) {
        return Promise.resolve(
          jsonResponse({
            valid: true,
            normalized_plan: {},
            plan_hash: "abcdef1234567890",
            normalized_ir: {},
            compiled_hash: "1234567890abcdef",
            warnings: [],
          }),
        );
      }
      if (url.includes("/api/strategies/plan/validate")) {
        return Promise.resolve(
          jsonResponse({
            valid: true,
            normalized_plan: {},
            plan_hash: "abcdef1234567890",
            warnings: [],
          }),
        );
      }
      if (method === "POST" && /\/api\/strategies$/.test(url)) {
        postCount += 1;
        createBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
        return Promise.resolve(jsonResponse({ strategy_id: "strat-new" }));
      }
      if (url.includes("/api/accounts")) return Promise.resolve(jsonResponse({ accounts: [] }));
      return undefined;
    },
  ],
  { onRequest: ({ url }) => requestedUrls.push(url) },
);

let wrappers: ReturnType<typeof mount>[] = [];

function mountWizard(): ReturnType<typeof mount> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  const wrapper = mount(
    {
      components: { StrategyWizardView, NMessageProvider },
      template: `<n-message-provider><StrategyWizardView /></n-message-provider>`,
    },
    { attachTo: document.body, global: { plugins: [pinia] } },
  );
  wrappers.push(wrapper);
  return wrapper;
}

function byTestId<T extends HTMLElement = HTMLElement>(id: string): T | null {
  return document.querySelector<T>(`[data-testid="${id}"]`);
}

function inputOf(testId: string): HTMLInputElement | null {
  const element = byTestId(testId);
  if (!element) return null;
  return element instanceof HTMLInputElement ? element : element.querySelector("input");
}

function setInput(testId: string, value: string) {
  const input = inputOf(testId);
  if (!input) throw new Error(`未找到输入框：${testId}`);
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function click(testId: string) {
  const element = byTestId<HTMLButtonElement>(testId);
  if (!element) throw new Error(`未找到按钮：${testId}`);
  element.click();
}

function bodyText(): string {
  return document.body.textContent ?? "";
}

beforeEach(() => {
  push.mockReset();
  postCount = 0;
  requestedUrls.length = 0;
  createBodies.length = 0;
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  // n-select 虚拟列表在 jsdom 下需要 matchMedia。
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
  Element.prototype.scrollTo = () => {};
  vi.stubGlobal("fetch", vi.fn(strategyWizardFetch));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

async function fillStep1() {
  await fillStep1AndReturn();
}

async function fillStep1AndReturn(): Promise<ReturnType<typeof mount>> {
  const wrapper = mountWizard();
  await flushPromises();
  await flushPromises();
  setInput("wizard-name", "B8 测试策略");
  await flushPromises();
  return wrapper;
}

async function goToStep3() {
  await fillStep1();
  click("wizard-next");
  await flushPromises();
  click("wizard-next");
  await flushPromises();
}

describe("新建策略向导", () => {
  it("Step 1 显示三种常用预设与品种树，无 JSON 文本域", async () => {
    await fillStep1();
    expect(bodyText()).toContain("单周期");
    expect(bodyText()).toContain("方向+触发");
    expect(bodyText()).toContain("多阶段");
    expect(byTestId("wizard-instruments")).not.toBeNull();
    const textareas = Array.from(document.querySelectorAll("textarea"));
    expect(textareas.every((item) => !item.value.includes("{"))).toBe(true);
  });

  it("常用策略来源仅提供三种预设：不展示模板选项，也不请求模板接口", async () => {
    const wrapper = await fillStep1AndReturn();
    const wizard = wrapper.findComponent(StrategyWizardView);
    const vm = wizard.vm as unknown as {
      commonOptions: Array<{ label: string; value: string }>;
      commonSource: string;
    };
    expect(vm.commonOptions).toEqual([
      { label: "预设 · 单周期", value: "single" },
      { label: "预设 · 方向+触发", value: "direction" },
      { label: "预设 · 多阶段", value: "multi" },
    ]);
    expect(byTestId("wizard-common-source")).not.toBeNull();
    expect(bodyText()).toContain("常用策略来源");
    expect(bodyText()).not.toContain("模板");
    expect(requestedUrls.some((url) => url.includes("/api/strategies/templates"))).toBe(false);

    for (const [value, label] of [
      ["direction", "方向+触发"],
      ["multi", "多阶段"],
      ["single", "单周期"],
    ] as const) {
      click(`wizard-preset-${value}`);
      await flushPromises();
      const card = byTestId(`wizard-preset-${value}`);
      expect(card?.classList.contains("active")).toBe(true);
      expect(card?.textContent).toContain(label);
      expect(vm.commonSource).toBe(value);
    }
  });

  it("Step 2 显示条件树与线性阶段链，执行时点文案可见", async () => {
    await fillStep1();
    click("wizard-next");
    await flushPromises();

    expect(byTestId("stage-chain")).not.toBeNull();
    expect(bodyText()).toContain("信号在触发周期 K 线收盘时产生；订单在下一根执行周期开盘执行。");
    expect(bodyText()).toContain("下一根开盘");
    expect(bodyText()).toContain("不设等待根数。");
  });

  it("阶段名为空时阻断下一步，并在顶部汇总第 2 步问题", async () => {
    await fillStep1();
    click("wizard-next");
    await flushPromises();

    const input = document.querySelector<HTMLInputElement>(".name-input input");
    expect(input).not.toBeNull();
    input!.value = "";
    input!.dispatchEvent(new Event("input", { bubbles: true }));
    await flushPromises();

    click("wizard-next");
    await flushPromises();

    const summary = byTestId("wizard-issue-summary");
    expect(summary?.textContent).toContain("第 2 步");
    expect(summary?.textContent).toContain("请填写阶段名");
  });

  it("trigger 变更同步预设条件周期，条件树不出现旧周期/空白", async () => {
    const wrapper = await fillStep1AndReturn();
    click("wizard-next");
    await flushPromises();

    const wizard = wrapper.findComponent(StrategyWizardView);
    const vm = wizard.vm as unknown as { trigger: string; stages: Array<{ condition: unknown }> };
    vm.trigger = "30m";
    await flushPromises();

    const node = vm.stages[0].condition as {
      children: Array<{ left: { tf: string }; right: { tf: string } }>;
    };
    expect(node.children[0].left.tf).toBe("30m");
    expect(node.children[0].right.tf).toBe("30m");
  });

  it("错误显示在输入所在步，且切步后不消失", async () => {
    const wrapper = await fillStep1AndReturn();
    click("wizard-next");
    await flushPromises();

    const input = document.querySelector<HTMLInputElement>(".name-input input");
    input!.value = "";
    input!.dispatchEvent(new Event("input", { bubbles: true }));
    await flushPromises();
    click("wizard-next");
    await flushPromises();

    const stageField = document.querySelector('[data-issue-field^="stage-"]');
    expect(stageField?.textContent).toContain("请填写阶段名");

    const wizard = wrapper.findComponent(StrategyWizardView);
    const vm = wizard.vm as unknown as { step: number };
    vm.step = 1;
    await flushPromises();
    expect(byTestId("wizard-issue-summary")?.textContent).toContain("第 2 步");
  });

  it("自定义策略：CodeMirror + PLAN 元数据 + 参数定义，无 JSON 文本域", async () => {
    mountWizard();
    await flushPromises();
    await flushPromises();
    setInput("wizard-name", "自定义 B8 策略");

    const radio = Array.from(document.querySelectorAll<HTMLElement>(".n-radio-button")).find((item) => (item.textContent ?? "").trim() === "自定义策略");
    expect(radio).toBeDefined();
    radio!.click();
    await flushPromises();

    click("wizard-next");
    await flushPromises();

    expect(byTestId("code-editor-stub")).not.toBeNull();
    expect(byTestId("custom-rule-id-0")).not.toBeNull();
    expect(bodyText()).toContain("执行计划规则");
    expect(bodyText()).toContain("参数定义");
    expect(bodyText()).toContain("ctx.set_phase");
    const textareas = Array.from(document.querySelectorAll("textarea"));
    expect(textareas.every((item) => !item.value.includes('"schema_version"'))).toBe(true);
  });

  it("双击“创建策略”只发一次创建请求", async () => {
    await goToStep3();
    expect(bodyText()).toContain("执行链路（只读）");

    const submit = byTestId<HTMLButtonElement>("wizard-submit");
    expect(submit).not.toBeNull();
    submit!.click();
    submit!.click();
    await flushPromises();
    await flushPromises();

    expect(postCount).toBe(1);
    expect(push).toHaveBeenCalledWith("/strategies/strat-new");
  });

  it("常用预设提交 mode=IR + plan + ir，不发 code", async () => {
    await goToStep3();
    click("wizard-submit");
    await flushPromises();
    await flushPromises();

    expect(createBodies).toHaveLength(1);
    const body = createBodies[0];
    expect(body.mode).toBe("IR");
    expect(body.plan).toMatchObject({ schema_version: 1, source: "form_generated" });
    expect(body.ir).toMatchObject({ schema_version: 1 });
    expect(body).not.toHaveProperty("code");
    expect(body).not.toHaveProperty("source_code");
  });

  it("自定义策略提交 mode=CODE + plan + source_code + code.entrypoints", async () => {
    mountWizard();
    await flushPromises();
    await flushPromises();
    setInput("wizard-name", "自定义 B8 策略");

    const radio = Array.from(document.querySelectorAll<HTMLElement>(".n-radio-button")).find((item) => (item.textContent ?? "").trim() === "自定义策略");
    radio!.click();
    await flushPromises();

    click("wizard-next");
    await flushPromises();
    click("wizard-next");
    await flushPromises();

    click("wizard-submit");
    await flushPromises();
    await flushPromises();

    expect(createBodies).toHaveLength(1);
    const body = createBodies[0];
    expect(body.mode).toBe("CODE");
    expect(body.plan).toMatchObject({ schema_version: 1, source: "custom_code" });
    expect(String(body.source_code)).toContain("class Rule1(Strategy)");
    expect(body.code).toEqual({ entrypoints: { rule_1: "Rule1" } });
    expect(body).not.toHaveProperty("ir");
  });

  it("旧模板来源值不生效：不请求模板接口，仍以预设 IR 创建且不提交模板字段", async () => {
    const wrapper = await fillStep1AndReturn();
    const wizard = wrapper.findComponent(StrategyWizardView);
    const vm = wizard.vm as unknown as { commonSource: string };
    vm.commonSource = "template:DEFAULT_TREND_ATR";
    await flushPromises();

    expect(bodyText()).not.toContain("模板");
    click("wizard-next");
    await flushPromises();
    click("wizard-next");
    await flushPromises();
    click("wizard-submit");
    await flushPromises();
    await flushPromises();

    expect(createBodies).toHaveLength(1);
    const body = createBodies[0];
    expect(body.mode).toBe("IR");
    expect(body.plan).toMatchObject({ schema_version: 1, source: "form_generated" });
    expect(body).not.toHaveProperty("template_key");
    expect(body).not.toHaveProperty("params");
    expect(requestedUrls.some((url) => url.includes("/api/strategies/templates"))).toBe(false);
  });
});
