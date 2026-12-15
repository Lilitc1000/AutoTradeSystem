/** 策略详情表单纯逻辑：版本 payload / dry-run 草稿 / 订阅校验预填 / 实例 PLAN 派生。 */

import { describe, expect, it } from "vitest";
import type { StrategyDetail, StrategyVersion } from "../src/api/strategies";
import type { StrategyPlan } from "../src/lib/strategy_ir";
import { defaultRiskForm } from "../src/lib/risk_limits";
import {
  buildDryRunDraft,
  buildVersionPayload,
  instanceIntervalsOf,
  instancePlanOf,
  instanceSymbolsOf,
  prefillSubscriptionRows,
  validateSubscriptionRows,
  type BuildVersionPayloadInput,
} from "../src/features/strategy/lib/detail_form";

const FORM_PLAN: StrategyPlan = {
  schema_version: 1,
  source: "form_generated",
  universe: { mode: "symbols", symbols: ["rb", "i"] },
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [{ id: "main", name: "主规则", summary: "", execution: { timeframe: "1m", mode: "next_open" } }],
};

function formVersion(overrides: Partial<StrategyVersion> = {}): StrategyVersion {
  return {
    version: 1,
    kind: "IR",
    params: {},
    code: "",
    code_hash: null,
    params_schema: {},
    changelog: "初始版本",
    created_at: "2026-11-15T09:00:00",
    plan: FORM_PLAN,
    ir: { schema_version: 1, rules: [] },
    ...overrides,
  };
}

function formDetail(overrides: Partial<StrategyDetail> = {}): StrategyDetail {
  const v = formVersion();
  return {
    id: 1,
    strategy_id: "strat-ir",
    name: "策略",
    type: "USER",
    universe: ["rb", "i"],
    status: "ACTIVE",
    created_at: "2026-11-15T09:00:00",
    code: "",
    params_schema: {},
    versions: [v],
    current_version: 1,
    kind: "IR",
    plan: FORM_PLAN,
    ir: { schema_version: 1, rules: [] },
    ...overrides,
  };
}

function formInput(overrides: Partial<BuildVersionPayloadInput> = {}): BuildVersionPayloadInput {
  return {
    detail: formDetail(),
    version: formVersion(),
    currentVersion: 1,
    paramFormValues: { fast_window: 5 },
    paramAllErrors: {},
    riskForm: defaultRiskForm(),
    riskEditable: true,
    editorCode: "",
    editorChangelog: "  调整参数  ",
    schemaObject: {},
    ...overrides,
  };
}

describe("buildVersionPayload", () => {
  it("IR：携带 PLAN/IR 与结构化 params，changelog 去空白", () => {
    const result = buildVersionPayload(formInput());
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.payload).toMatchObject({
      mode: "IR",
      plan: FORM_PLAN,
      params: { fast_window: 5 },
      changelog: "调整参数",
    });
    expect("source_code" in result.payload).toBe(false);
  });

  it("缺少版本/PLAN 时给中文原因且不进入字段级校验", () => {
    expect(buildVersionPayload(formInput({ version: null }))).toEqual({
      ok: false,
      message: "请先选择要保存/检查的版本",
      submitAttempted: false,
    });
    const noPlan = buildVersionPayload(formInput({ version: formVersion({ plan: null }), detail: formDetail({ plan: null }) }));
    expect(noPlan).toMatchObject({
      ok: false,
      message: "该版本缺少执行计划，不能保存新版本；请通过新建向导创建策略",
      submitAttempted: false,
    });
  });

  it("字段级错误优先于风控错误，并定位到参数 tab", () => {
    const result = buildVersionPayload(formInput({ paramAllErrors: { fast_window: "必须为正整数" }, riskForm: defaultRiskForm() }));
    expect(result).toMatchObject({
      ok: false,
      message: "必须为正整数",
      submitAttempted: true,
      tab: "params",
    });
  });

  it("风控非法时只回传 riskError，不覆盖 formError", () => {
    const result = buildVersionPayload(
      formInput({
        riskForm: {
          symbolEnabled: true,
          symbolPercent: 0,
          totalEnabled: false,
          totalPercent: null,
        },
      }),
    );
    expect(result).toMatchObject({ ok: false, message: null, submitAttempted: true });
    if (!result.ok) expect(result.riskError).toContain("单品种保证金占比");
  });

  it("IR 缺 IR 本体时阻断；运行中只读不写入 risk", () => {
    const missingIr = buildVersionPayload(formInput({ version: formVersion({ ir: null }), detail: formDetail({ ir: null }) }));
    expect(missingIr).toMatchObject({
      ok: false,
      message: "该规则策略版本缺少规则定义本体，不能保存新版本；请通过新建向导创建策略",
    });

    const readonly = buildVersionPayload(formInput({ riskEditable: false }));
    expect(readonly.ok).toBe(true);
    if (readonly.ok) expect(readonly.payload.params).toEqual({ fast_window: 5 });
  });

  it("CODE：入口映射必须与 PLAN 规则一一对应，缺失时定位源码 tab", () => {
    const codeVersion = formVersion({
      kind: "CODE",
      plan: FORM_PLAN,
      code_entrypoints: { main: "MainRule" },
      params_schema: { fast_window: { type: "integer" } },
    });
    const ok = buildVersionPayload(
      formInput({
        version: codeVersion,
        detail: formDetail({ kind: "CODE", code_entrypoints: { main: "MainRule" } }),
        editorCode: "class MainRule: pass",
      }),
    );
    expect(ok.ok).toBe(true);
    if (ok.ok) {
      expect(ok.payload).toMatchObject({
        mode: "CODE",
        source_code: "class MainRule: pass",
        entrypoints: { main: "MainRule" },
      });
    }

    const missing = buildVersionPayload(
      formInput({
        version: formVersion({ kind: "CODE", plan: FORM_PLAN, code_entrypoints: null }),
        detail: formDetail({ kind: "CODE", code_entrypoints: null }),
      }),
    );
    expect(missing).toMatchObject({
      ok: false,
      submitAttempted: true,
      tab: "code",
    });
    if (!missing.ok) expect(missing.message).toContain("code.entrypoints");
  });

  it("历史策略只读", () => {
    const result = buildVersionPayload(
      formInput({
        version: formVersion({ kind: "LEGACY" }),
        detail: formDetail({ kind: "LEGACY" }),
      }),
    );
    expect(result).toMatchObject({
      ok: false,
      message: "历史策略只读，不能保存新版本",
      submitAttempted: true,
    });
  });
});

describe("buildDryRunDraft", () => {
  it("CODE 草稿包装 entrypoints；sample_profile 固定 default", () => {
    const draft = buildDryRunDraft({
      mode: "CODE",
      plan: FORM_PLAN,
      source_code: "code",
      entrypoints: { main: "MainRule" },
      params_schema: { fast_window: { type: "integer" } },
      params: { fast_window: 5 },
      changelog: "",
    });
    expect(draft).toEqual({
      mode: "CODE",
      plan: FORM_PLAN,
      source_code: "code",
      code: { entrypoints: { main: "MainRule" } },
      params_schema: { fast_window: { type: "integer" } },
      params: { fast_window: 5 },
      sample_profile: "default",
    });
  });

  it("IR 草稿不带 code", () => {
    const draft = buildDryRunDraft({
      mode: "IR",
      plan: FORM_PLAN,
      ir: { schema_version: 1, rules: [] },
      params: { fast_window: 5 },
      changelog: "",
    });
    expect(draft).toEqual({
      mode: "IR",
      plan: FORM_PLAN,
      ir: { schema_version: 1, rules: [] },
      params: { fast_window: 5 },
      sample_profile: "default",
    });
  });
});

describe("订阅校验与预填", () => {
  it("空、缺字段、重复分别给出中文原因", () => {
    expect(validateSubscriptionRows([])).toBe("至少需要一个订阅");
    expect(validateSubscriptionRows([{ symbol: "", interval: "15m" }])).toBe("订阅品种和周期都不能为空");
    expect(
      validateSubscriptionRows([
        { symbol: "rb", interval: "15m" },
        { symbol: "rb", interval: "15m" },
      ]),
    ).toBe("订阅 rb@15m 重复");
    expect(validateSubscriptionRows([{ symbol: "rb", interval: "15m" }])).toBeNull();
  });

  it("按品种 × 周期笛卡尔预填，空集合回退 rb@15m", () => {
    expect(prefillSubscriptionRows(["rb", "i"], ["15m", "1m"])).toEqual([
      { symbol: "rb", interval: "15m" },
      { symbol: "rb", interval: "1m" },
      { symbol: "i", interval: "15m" },
      { symbol: "i", interval: "1m" },
    ]);
    expect(prefillSubscriptionRows([], [])).toEqual([{ symbol: "rb", interval: "15m" }]);
  });
});

describe("实例 FORM_PLAN 派生", () => {
  it("当前版本缺版本快照时回退详情顶层 FORM_PLAN", () => {
    expect(instancePlanOf(formDetail(), formVersion({ plan: null }), 1)).toBe(FORM_PLAN);
    expect(instancePlanOf(formDetail(), formVersion({ version: 2, plan: null }), 1)).toBe(FORM_PLAN);
  });

  it("品种取 FORM_PLAN universe 并去重；周期缺省回退 15m", () => {
    expect(instanceSymbolsOf(FORM_PLAN, formDetail())).toEqual(["rb", "i"]);
    expect(instanceIntervalsOf(FORM_PLAN)).toEqual(["15m"]);
    expect(instanceIntervalsOf(null)).toEqual(["15m"]);
    expect(instanceSymbolsOf(null, formDetail({ universe: ["hc"] }))).toEqual(["hc"]);
  });
});
