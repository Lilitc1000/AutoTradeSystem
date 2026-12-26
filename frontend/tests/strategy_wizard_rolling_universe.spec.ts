/** 新建策略向导 · 自动跟踪品种来源：
 *  来源切换保留手动草稿、条件校验与权限提示、参考名单加载/空/未生成/失败/旧结果/刷新、
 *  确认摘要与 IR/CODE 自动计划提交、模板自动来源阻断、服务端字段错误回填。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import StrategyWizardView from "../src/features/strategy/StrategyWizardView.vue";
import { useAuthStore } from "../src/stores/auth";
import { DEFAULT_ROLLING_POLICY, ROLLING_CODE_NOTE } from "../src/lib/rollingUniverse";
import { createFetchStub, jsonResponse } from "./helpers/http";

const ruWizardRouter = { push: vi.fn() };
vi.mock("vue-router", () => ({
  useRouter: () => ruWizardRouter,
}));
vi.mock("../src/features/strategy/components/CodeEditor.vue", () => ({
  default: { props: ["modelValue"], template: '<div data-testid="code-editor-stub">{{ modelValue }}</div>' },
}));

const RU_INSTRUMENTS = [
  {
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
  },
  {
    symbol: "i",
    name: "铁矿石",
    exchange: "DCE",
    multiplier: "100",
    tick_size: "0.5",
    liquidity_group: "GATE_100K",
    retail_grade: "UNKNOWN",
    retail_grade_label: "数据不足",
    default_selected: false,
    last_close: 800,
    prev_close: 795,
    change_pct: 0.63,
    has_minute: true,
  },
];

const RU_TEMPLATE = {
  key: "DEFAULT_TREND_ATR",
  name: "默认趋势 ATR",
  description: "模板内置 15m 趋势规则",
  params_schema: {},
  default_params: {},
};

const RU_READY_MEMBERS = [
  { symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" },
  { symbol: "i", name: "铁矿石", group: "GATE_100K", avg_turnover_yuan: "123456000000" },
];

let ruWizardPreviewBodies: Record<string, unknown>[] = [];
let ruWizardCreateBodies: Record<string, unknown>[] = [];
let ruWizardTemplates: Record<string, unknown>[] = [RU_TEMPLATE];
let ruWizardPreviewMode: "ready" | "empty" | "not_ready" | "error" | "deferred" = "ready";
let ruWizardPreviewResolvers: Array<(response: Response) => void> = [];
let ruWizardValidateResponse: Response | null = null;
let ruWizardCreateResponse: Response | null = null;

function ruPreviewResponse(policy: Record<string, unknown>, members: typeof RU_READY_MEMBERS = RU_READY_MEMBERS): Response {
  return jsonResponse({
    policy,
    policy_hash: "a".repeat(64),
    as_of_trading_day: "2026-12-25",
    effective_trading_day: "2026-12-28",
    evaluated_at: "2026-12-25T14:02:11",
    source: "computed",
    members,
    exclusions: members.length ? [{ symbol: "j", name: "焦炭", reason_code: "INSUFFICIENT_HISTORY" }] : [],
    counts: members.length ? { registered: 3, evaluated: 3, members: members.length, excluded: 1 } : { registered: 3, evaluated: 2, members: 0, excluded: 0 },
  });
}

const ruWizardFetch = createFetchStub([
  ({ pathname, method, init }) => {
    if (pathname === "/api/market/instruments") {
      return Promise.resolve(jsonResponse({ instruments: RU_INSTRUMENTS, liquidity_meta: { default_symbols: ["rb"] } }));
    }
    if (pathname === "/api/strategies/templates") {
      return Promise.resolve(jsonResponse({ templates: ruWizardTemplates }));
    }
    if (method === "POST" && pathname === "/api/universe/preview") {
      const body = JSON.parse(String(init?.body ?? "{}")) as { policy?: Record<string, unknown> };
      ruWizardPreviewBodies.push(body);
      if (ruWizardPreviewMode === "deferred") {
        return new Promise<Response>((resolve) => ruWizardPreviewResolvers.push(resolve));
      }
      if (ruWizardPreviewMode === "not_ready") {
        return Promise.resolve(jsonResponse({ detail: { code: "UNIVERSE_DATA_NOT_READY", message: "尚无 finalized 行情日或历史快照" } }, 422));
      }
      if (ruWizardPreviewMode === "error") {
        return Promise.resolve(jsonResponse({ detail: { code: "UNIVERSE_DATA_UNAVAILABLE", message: "行情数据不可用" } }, 503));
      }
      const policy = body.policy ?? {};
      if (ruWizardPreviewMode === "empty") return Promise.resolve(ruPreviewResponse(policy, []));
      return Promise.resolve(ruPreviewResponse(policy));
    }
    if (pathname === "/api/strategies/ir/validate" || pathname === "/api/strategies/plan/validate") {
      if (ruWizardValidateResponse) return Promise.resolve(ruWizardValidateResponse.clone());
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
    if (method === "POST" && pathname === "/api/strategies") {
      ruWizardCreateBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      if (ruWizardCreateResponse) return Promise.resolve(ruWizardCreateResponse.clone());
      return Promise.resolve(jsonResponse({ strategy_id: "strat-auto" }));
    }
    if (pathname === "/api/accounts") return Promise.resolve(jsonResponse({ accounts: [] }));
    return undefined;
  },
]);

class RuResizeObserver {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

let ruWizardWrappers: ReturnType<typeof mount>[] = [];

function ruByTestId<T extends HTMLElement = HTMLElement>(id: string): T | null {
  return document.querySelector<T>(`[data-testid="${id}"]`);
}

function ruBodyText(): string {
  return document.body.textContent ?? "";
}

function ruInputOf(testId: string): HTMLInputElement | null {
  const element = ruByTestId(testId);
  if (!element) return null;
  return element instanceof HTMLInputElement ? element : element.querySelector("input");
}

function ruSetInput(testId: string, value: string): void {
  const input = ruInputOf(testId);
  if (!input) throw new Error(`未找到输入框：${testId}`);
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function ruClick(testId: string): void {
  const element = ruByTestId<HTMLButtonElement>(testId);
  if (!element) throw new Error(`未找到按钮：${testId}`);
  element.click();
}

function ruClickRadio(label: string): void {
  const target = Array.from(document.querySelectorAll<HTMLElement>(".n-radio-button")).find((item) => (item.textContent ?? "").trim().includes(label));
  if (!target) throw new Error(`未找到单选：${label}`);
  target.click();
}

function ruCheckbox(label: string): HTMLElement {
  const box = Array.from(document.querySelectorAll<HTMLElement>(".n-checkbox")).find((item) => (item.textContent ?? "").trim() === label);
  if (!box) throw new Error(`未找到复选：${label}`);
  return box;
}

function ruToggleGroup(label: string): void {
  ruCheckbox(label).click();
}

async function ruSettle(): Promise<void> {
  await flushPromises();
  await flushPromises();
}

function ruMountWizard(): ReturnType<typeof mount> {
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
  ruWizardWrappers.push(wrapper);
  return wrapper;
}

async function ruOpenWizard(): Promise<ReturnType<typeof mount>> {
  const wrapper = ruMountWizard();
  await ruSettle();
  ruSetInput("wizard-name", "自动跟踪测试策略");
  await flushPromises();
  return wrapper;
}

async function ruEnterAuto(): Promise<void> {
  ruClickRadio("自动跟踪");
  await ruSettle();
}

function ruWizardVm(wrapper: ReturnType<typeof mount>): { universeKeys: string[]; commonSource: string; rolling: { source: { value: string } } } {
  return wrapper.findComponent(StrategyWizardView).vm as unknown as {
    universeKeys: string[];
    commonSource: string;
    rolling: { source: { value: string } };
  };
}

beforeEach(() => {
  ruWizardRouter.push.mockReset();
  ruWizardPreviewBodies = [];
  ruWizardCreateBodies = [];
  ruWizardTemplates = [RU_TEMPLATE];
  ruWizardPreviewMode = "ready";
  ruWizardPreviewResolvers = [];
  ruWizardValidateResponse = null;
  ruWizardCreateResponse = null;
  vi.stubGlobal("ResizeObserver", RuResizeObserver);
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
  vi.stubGlobal("fetch", vi.fn(ruWizardFetch));
});

afterEach(() => {
  for (const wrapper of ruWizardWrappers) wrapper.unmount();
  ruWizardWrappers = [];
  vi.unstubAllGlobals();
});

describe("向导自动跟踪：来源切换与参考名单", () => {
  it("默认手动选择；切到自动跟踪隐藏品种树、保留手动勾选，并按默认条件加载参考名单", async () => {
    const wrapper = await ruOpenWizard();
    const vm = ruWizardVm(wrapper);
    const manualKeys = [...vm.universeKeys];

    expect(ruByTestId("wizard-instruments")).not.toBeNull();
    expect(ruByTestId("wizard-auto-universe")).toBeNull();
    expect(ruWizardPreviewBodies).toHaveLength(0);
    expect(ruByTestId("wizard-universe-source")?.querySelector(".n-radio-button--checked")?.textContent).toContain("手动选择");
    expect(ruBodyText()).not.toContain("已选手动品种会保留");

    await ruEnterAuto();
    expect(ruByTestId("wizard-instruments")).toBeNull();
    expect(ruByTestId("wizard-auto-universe")).not.toBeNull();
    expect(vm.rolling.source.value).toBe("auto");
    expect(ruWizardPreviewBodies).toHaveLength(1);
    expect(ruWizardPreviewBodies[0].policy).toEqual(DEFAULT_ROLLING_POLICY);

    expect(ruBodyText()).toContain("自动跟踪条件");
    expect(ruBodyText()).toContain("已选手动品种会保留；切回「手动选择」可继续使用。");
    expect(ruBodyText()).toContain("所选分组内，所有已注册且有完整行情数据的品种都参与筛选；实际运行名单受单实例最大订阅品种数配额限制");
    expect(ruBodyText()).toContain("每日收盘后评估，下一交易日开始生效（含夜盘；周五夜盘归下一交易日）。");
    expect(ruBodyText()).toContain("共 2 个品种符合条件，按最近 20 个交易日日均成交额从高到低排列。");
    expect(ruByTestId("rolling-preview-member-rb")?.textContent).toContain("44.89");
    expect(ruByTestId("rolling-preview-member-rb")?.textContent).toContain("散户可做");
    expect(ruByTestId("rolling-preview-member-i")?.textContent).toContain("1,234.56");
    expect(ruCheckbox("散户可做").getAttribute("aria-checked")).toBe("true");
    expect(ruCheckbox("10 万门槛").getAttribute("aria-checked")).toBe("false");
    expect(ruCheckbox("50 万门槛").getAttribute("aria-checked")).toBe("false");
    expect(ruByTestId("wizard-universe-source")?.querySelector(".n-radio-button--checked")?.textContent).toContain("自动跟踪");
    expect(ruBodyText()).not.toContain("所选分组包含门槛品种");

    ruClickRadio("手动选择");
    await ruSettle();
    expect(ruByTestId("wizard-instruments")).not.toBeNull();
    expect(ruByTestId("wizard-auto-universe")).toBeNull();
    expect(vm.universeKeys).toEqual(manualKeys);
    expect(ruBodyText()).not.toContain("已选手动品种会保留");

    await ruEnterAuto();
    expect(ruByTestId("wizard-auto-universe")).not.toBeNull();
    expect(ruWizardPreviewBodies).toHaveLength(1);
    expect(ruByTestId("rolling-preview-table")).not.toBeNull();
  });

  it("首次加载显示骨架与“正在计算参考名单…”；响应到达后替换为就绪名单", async () => {
    ruWizardPreviewMode = "deferred";
    await ruOpenWizard();
    await ruEnterAuto();
    expect(ruByTestId("rolling-preview-loading")?.textContent).toContain("正在计算参考名单…");
    expect(ruByTestId("rolling-preview-table")).toBeNull();
    expect(ruWizardPreviewResolvers).toHaveLength(1);

    const body = ruWizardPreviewBodies[0];
    ruWizardPreviewResolvers[0](ruPreviewResponse(body.policy as Record<string, unknown>));
    await ruSettle();
    expect(ruByTestId("rolling-preview-loading")).toBeNull();
    expect(ruByTestId("rolling-preview-member-rb")).not.toBeNull();
    expect(ruByTestId("rolling-preview-summary")?.textContent).toContain("共 2 个品种符合条件");
  });

  it("条件修改后保留旧结果并标注“条件已修改”；点更新后按新条件重新取数并替换", async () => {
    await ruOpenWizard();
    await ruEnterAuto();
    expect(ruBodyText()).toContain("共 2 个品种符合条件，按最近 20 个交易日日均成交额从高到低排列。");

    ruSetInput("rolling-window-days", "30");
    await ruSettle();
    expect(ruByTestId("rolling-preview-dirty")?.textContent).toBe("条件已修改，以下为修改前的参考名单。");
    expect(ruByTestId("rolling-preview-table")?.textContent).toContain("rb");
    expect(ruWizardPreviewBodies).toHaveLength(1);

    ruClick("rolling-preview-refresh");
    await ruSettle();
    expect(ruWizardPreviewBodies).toHaveLength(2);
    expect(ruWizardPreviewBodies[1].policy).toMatchObject({ window_trading_days: 30, min_avg_turnover_yuan: 2_000_000_000 });
    expect(ruByTestId("rolling-preview-dirty")).toBeNull();
    expect(ruByTestId("rolling-preview-summary")?.textContent).toBe("共 2 个品种符合条件，按最近 30 个交易日日均成交额从高到低排列。");
  });

  it("尚未生成：说明首次评估成功后才生成名单，不阻塞继续创建", async () => {
    ruWizardPreviewMode = "not_ready";
    await ruOpenWizard();
    await ruEnterAuto();
    expect(ruByTestId("rolling-preview-not-ready")?.textContent).toContain("参考名单尚未生成。");
    expect(ruByTestId("rolling-preview-not-ready")?.textContent).toContain("创建后将在首次评估成功时生成名单，并自下一交易日起生效；此前不会新开仓。");
    expect(ruByTestId("rolling-preview-table")).toBeNull();

    ruClick("wizard-next");
    await ruSettle();
    expect(ruByTestId("stage-chain")).not.toBeNull();
  });

  it("合法空名单：给出明确空态与不会新开仓说明，不显示为加载失败", async () => {
    ruWizardPreviewMode = "empty";
    await ruOpenWizard();
    await ruEnterAuto();
    expect(ruByTestId("rolling-preview-empty")?.textContent).toContain("当前条件下没有符合条件的品种。");
    expect(ruBodyText()).toContain("仍可创建自动跟踪策略；名单为空时不会新开仓。");
    expect(ruByTestId("rolling-preview-error")).toBeNull();
    expect(ruByTestId("rolling-preview-table")).toBeNull();
  });

  it("加载失败：卡片内可重试，重试成功后替换为名单", async () => {
    ruWizardPreviewMode = "error";
    await ruOpenWizard();
    await ruEnterAuto();
    expect(ruByTestId("rolling-preview-error")?.textContent).toContain("参考名单加载失败，暂时无法预览。");
    expect(ruByTestId("rolling-preview-error")?.textContent).toContain("可重试；仍可继续创建，创建后由系统自动评估。");

    ruWizardPreviewMode = "ready";
    ruClick("rolling-preview-retry");
    await ruSettle();
    expect(ruWizardPreviewBodies).toHaveLength(2);
    expect(ruByTestId("rolling-preview-error")).toBeNull();
    expect(ruByTestId("rolling-preview-member-rb")).not.toBeNull();
    expect(ruByTestId("rolling-preview-member-rb")?.textContent).toContain("44.89");
  });

  it("条件校验就近显示错误、阻断下一步；含门槛组时加重权限提示", async () => {
    await ruOpenWizard();
    await ruEnterAuto();

    ruSetInput("rolling-window-days", "0");
    await flushPromises();
    expect(ruByTestId("rolling-window-error")?.textContent).toBe("统计窗口需为正整数。");
    ruClick("wizard-next");
    await ruSettle();
    expect(ruByTestId("stage-chain")).toBeNull();
    expect(ruByTestId("wizard-issue-summary")?.textContent).toContain("统计窗口需为正整数。");

    ruSetInput("rolling-window-days", "20");
    ruSetInput("rolling-min-turnover-yi", "1.234");
    await flushPromises();
    expect(ruByTestId("rolling-threshold-error")?.textContent).toBe("日均成交额门槛需为大于 0 的数字。");
    expect(ruByTestId("rolling-window-error")).toBeNull();

    ruSetInput("rolling-min-turnover-yi", "20.35");
    await flushPromises();
    expect(ruByTestId("rolling-threshold-error")).toBeNull();
    expect(ruByTestId("rolling-preview-dirty")).not.toBeNull();

    ruToggleGroup("散户可做");
    await flushPromises();
    expect(ruByTestId("rolling-groups-error")?.textContent).toBe("请至少选择一个准入分组。");
    expect(ruByTestId("rolling-gate-warning")).toBeNull();

    ruToggleGroup("10 万门槛");
    await flushPromises();
    expect(ruByTestId("rolling-groups-error")).toBeNull();
    expect(ruByTestId("rolling-gate-warning")?.textContent).toContain("自动跟踪只按行情数据筛选，不校验当前交易账号的交易权限。");
    expect(ruByTestId("rolling-gate-warning")?.textContent).toContain("所选分组包含门槛品种，请先确认账号可以交易。");
    expect(ruBodyText()).toContain("自动跟踪只按行情数据筛选，不校验当前交易账号的交易权限。");

    ruClick("wizard-next");
    await ruSettle();
    expect(ruByTestId("stage-chain")).not.toBeNull();
  });
});

describe("向导自动跟踪：确认页与提交载荷", () => {
  it("常用预设：确认页展示条件/评估生效/参考名单/权限提示，提交 auto PLAN 且不带手动 symbols", async () => {
    await ruOpenWizard();
    await ruEnterAuto();
    ruToggleGroup("10 万门槛");
    await flushPromises();
    ruClick("rolling-preview-refresh");
    await ruSettle();

    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-next");
    await ruSettle();

    expect(ruBodyText()).toContain("执行计划 · 自动跟踪 · 准入分组 散户可做、10 万门槛 · 最近 20 个交易日日均成交额 ≥ 20 亿元");
    expect(ruBodyText()).not.toContain("品种 未选择");
    expect(ruByTestId("wizard-confirm-tracking")?.textContent).toContain("散户可做、10 万门槛 · 最近 20 个交易日日均成交额 ≥ 20 亿元");
    expect(ruByTestId("wizard-confirm-evaluation")?.textContent).toContain("每日收盘后评估，下一交易日开始生效（含夜盘；周五夜盘归下一交易日）。");
    expect(ruByTestId("wizard-confirm-reference")?.textContent).toContain("2 个（截至 2026-12-25，仅供参考，以生效名单为准）");
    expect(ruByTestId("wizard-confirm-gate-warning")?.textContent).toContain("所选分组包含门槛品种，请先确认账号可以交易。");
    expect(ruBodyText()).toContain("品种来源");
    expect(ruBodyText()).toContain("自动跟踪");

    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();

    expect(ruWizardCreateBodies).toHaveLength(1);
    const body = ruWizardCreateBodies[0];
    expect(body.mode).toBe("IR");
    expect(body.name).toBe("自动跟踪测试策略");
    expect(body.universe).toEqual([]);
    const plan = body.plan as { universe: Record<string, unknown>; schema_version: number; source: string; rules: unknown[] };
    expect(plan.universe).toEqual({
      mode: "auto_turnover",
      eligibility_groups: ["RETAIL", "GATE_100K"],
      window_trading_days: 20,
      min_avg_turnover_yuan: 2_000_000_000,
      evaluation: "after_close",
      effective: "next_trading_day_first_session",
      removed_policy: "exit_only",
    });
    expect(plan.universe).not.toHaveProperty("symbols");
    expect((body.ir as { universe: Record<string, unknown> }).universe).toEqual(plan.universe);
    expect(plan.source).toBe("form_generated");
    expect(plan.rules).toHaveLength(1);
    expect(ruWizardRouter.push).toHaveBeenCalledWith("/strategies/strat-auto");
  });

  it("自定义代码：提示写死品种不覆盖跟踪条件，提交 CODE + auto PLAN 与 entrypoints", async () => {
    await ruOpenWizard();
    const customRadio = Array.from(document.querySelectorAll<HTMLElement>(".n-radio-button")).find((item) => (item.textContent ?? "").trim() === "自定义策略");
    customRadio!.click();
    await flushPromises();
    await ruEnterAuto();

    ruClick("wizard-next");
    await ruSettle();
    expect(ruByTestId("code-editor-stub")).not.toBeNull();
    expect(ruBodyText()).toContain(ROLLING_CODE_NOTE);

    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();

    expect(ruWizardCreateBodies).toHaveLength(1);
    const body = ruWizardCreateBodies[0];
    expect(body.mode).toBe("CODE");
    expect((body.plan as { universe: Record<string, unknown> }).universe).toMatchObject({
      mode: "auto_turnover",
      eligibility_groups: ["RETAIL"],
      window_trading_days: 20,
      min_avg_turnover_yuan: 2_000_000_000,
    });
    expect((body.plan as { universe: Record<string, unknown> }).universe).not.toHaveProperty("symbols");
    expect(String(body.source_code)).toContain("class Rule1(Strategy)");
    expect(body.code).toEqual({ entrypoints: { rule_1: "Rule1" } });
    expect(body).not.toHaveProperty("ir");
  });

  it("模板 + 自动跟踪：不再阻断，提交 universe_policy + 空 universe，不提交 plan/手动 symbols", async () => {
    const wrapper = await ruOpenWizard();
    const vm = ruWizardVm(wrapper);
    vm.commonSource = "template:DEFAULT_TREND_ATR";
    await ruSettle();

    await ruEnterAuto();
    expect(ruByTestId("rolling-universe-fields")).not.toBeNull();
    expect(ruWizardPreviewBodies).toHaveLength(1);

    ruClick("wizard-next");
    await ruSettle();
    expect(ruByTestId("stage-chain")).toBeNull();
    expect(ruBodyText()).toContain("模板策略已内置规则与执行方式，本页不编辑阶段链；参数在下一步填写。");
    expect(ruBodyText()).toContain("默认趋势 ATR");
    expect(ruBodyText()).toContain("品种来源");
    expect(ruBodyText()).toContain("自动跟踪");
    expect(ruBodyText()).toContain("散户可做 · 最近 20 个交易日日均成交额 ≥ 20 亿元");

    ruClick("wizard-next");
    await ruSettle();

    expect(ruByTestId("wizard-confirm-tracking")?.textContent).toContain("散户可做 · 最近 20 个交易日日均成交额 ≥ 20 亿元");
    expect(ruByTestId("wizard-confirm-evaluation")?.textContent).toContain("每日收盘后评估，下一交易日开始生效");
    expect(ruByTestId("wizard-confirm-reference")?.textContent).toContain("2 个（截至 2026-12-25，仅供参考，以生效名单为准）");

    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();

    expect(ruWizardCreateBodies).toHaveLength(1);
    const body = ruWizardCreateBodies[0];
    expect(body).toMatchObject({ template_key: "DEFAULT_TREND_ATR", name: "自动跟踪测试策略", universe: [], params: {} });
    expect(body.universe_policy).toEqual({
      mode: "auto_turnover",
      eligibility_groups: ["RETAIL"],
      window_trading_days: 20,
      min_avg_turnover_yuan: 2_000_000_000,
      evaluation: "after_close",
      effective: "next_trading_day_first_session",
      removed_policy: "exit_only",
    });
    expect(body).not.toHaveProperty("plan");
    expect(body).not.toHaveProperty("mode");
    expect(body).not.toHaveProperty("ir");
    expect(body).not.toHaveProperty("source_code");
    expect(body).not.toHaveProperty("code");
    expect(JSON.stringify(body)).not.toContain('"symbols"');
    expect(ruWizardRouter.push).toHaveBeenCalledWith("/strategies/strat-auto");
  });

  it("模板 + 自动跟踪：/universe_policy/... 字段错误回填第 1 步；generic policy 错误回第 1 步；修正后可再提交", async () => {
    const wrapper = await ruOpenWizard();
    const vm = ruWizardVm(wrapper);
    vm.commonSource = "template:DEFAULT_TREND_ATR";
    await ruSettle();
    await ruEnterAuto();
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-next");
    await ruSettle();

    ruWizardCreateResponse = jsonResponse(
      {
        detail: {
          code: "UNIVERSE_WINDOW_INVALID",
          message: "window_trading_days 必须在 1..250 区间",
          path: "/universe_policy/window_trading_days",
          context: { value: 300 },
        },
      },
      422,
    );
    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();
    expect(ruWizardCreateBodies).toHaveLength(1);
    expect(ruByTestId("rolling-window-error")?.textContent).toBe("统计窗口超出支持范围，请调整为 1–250 个交易日。");
    expect(ruByTestId("wizard-submit-error")?.textContent).toContain("统计窗口超出支持范围");
    expect(ruByTestId("rolling-universe-fields")).not.toBeNull();
    expect(ruByTestId("wizard-submit")).toBeNull();

    ruSetInput("rolling-window-days", "21");
    await flushPromises();
    expect(ruByTestId("rolling-window-error")).toBeNull();
    ruWizardCreateResponse = jsonResponse({ detail: { code: "UNIVERSE_POLICY_INVALID", message: "universe_policy 结构非法", path: "/universe_policy" } }, 422);
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();
    expect(ruWizardCreateBodies).toHaveLength(2);
    expect(ruByTestId("wizard-submit-error")?.textContent).toBe("自动跟踪条件无效，请检查后重试。");
    expect(ruByTestId("rolling-universe-fields")).not.toBeNull();
    expect(ruByTestId("rolling-window-days")).not.toBeNull();

    ruWizardCreateResponse = null;
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();
    expect(ruWizardCreateBodies).toHaveLength(3);
    expect((ruWizardCreateBodies[2].universe_policy as { window_trading_days: number }).window_trading_days).toBe(21);
    expect(ruWizardCreateBodies[2].universe).toEqual([]);
    expect(ruWizardRouter.push).toHaveBeenCalledTimes(1);
  });

  it("模板 + 自动跟踪：同模板单副本 409 按后端中文错误正常显示，不误判为字段错误", async () => {
    const wrapper = await ruOpenWizard();
    const vm = ruWizardVm(wrapper);
    vm.commonSource = "template:DEFAULT_TREND_ATR";
    await ruSettle();
    await ruEnterAuto();
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-next");
    await ruSettle();

    ruWizardCreateResponse = jsonResponse(
      {
        detail: {
          code: "TEMPLATE_INSTANCE_EXISTS",
          message: "你已有该模板策略，请直接编辑或另建自定义策略",
          context: { template_key: "DEFAULT_TREND_ATR" },
        },
      },
      409,
    );
    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();

    expect(ruWizardCreateBodies).toHaveLength(1);
    expect(ruByTestId("wizard-submit-error")?.textContent).toContain("你已有该模板策略，请直接编辑或另建自定义策略");
    expect(ruBodyText()).not.toContain("自动跟踪条件无效");
    expect(ruByTestId("rolling-window-error")).toBeNull();
    expect(ruByTestId("wizard-submit")).not.toBeNull();
    expect(ruWizardRouter.push).not.toHaveBeenCalled();
  });

  it("服务端字段错误映射回对应条件字段并阻断提交；修改字段后清除错误可再次提交", async () => {
    await ruOpenWizard();
    await ruEnterAuto();
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-next");
    await ruSettle();

    ruWizardValidateResponse = jsonResponse(
      {
        detail: {
          code: "UNIVERSE_WINDOW_INVALID",
          message: "window_trading_days 必须在 1..250 区间",
          path: "/plan/universe/window_trading_days",
          context: { value: 300 },
        },
      },
      422,
    );
    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();

    expect(ruWizardCreateBodies).toHaveLength(0);
    expect(ruByTestId("rolling-window-error")?.textContent).toBe("统计窗口超出支持范围，请调整为 1–250 个交易日。");
    expect(ruByTestId("stage-chain")).toBeNull();

    ruSetInput("rolling-window-days", "21");
    await flushPromises();
    expect(ruByTestId("rolling-window-error")).toBeNull();
    ruWizardValidateResponse = null;
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-next");
    await ruSettle();
    ruClick("wizard-submit");
    await ruSettle();
    await ruSettle();

    expect(ruWizardCreateBodies).toHaveLength(1);
    expect((ruWizardCreateBodies[0].plan as { universe: { window_trading_days: number } }).universe.window_trading_days).toBe(21);
  });
});
