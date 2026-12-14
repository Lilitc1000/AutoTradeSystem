/** 策略参数 schema → 表单（S-09/R-03）：解析、默认值合并、校验。 */

import { describe, expect, it } from "vitest";
import {
  buildParamFields,
  buildParamSchema,
  buildParamValues,
  normalizeParamOptions,
  normalizeParamType,
  paramTypeLabel,
  validateParamValues,
  type ParamDefinitionDraft,
} from "../src/lib/paramsSchema";

describe("参数 schema 解析", () => {
  it("参数类型显示中文标签；未知类型保留原值", () => {
    expect(paramTypeLabel("int")).toBe("数字");
    expect(paramTypeLabel("float")).toBe("数字");
    expect(paramTypeLabel("bool")).toBe("布尔");
    expect(paramTypeLabel("string")).toBe("文本");
    expect(paramTypeLabel("enum")).toBe("枚举");
    expect(paramTypeLabel("custom")).toBe("未知（custom）");
  });

  it("对象描述：label/type/min/max/step/options/description", () => {
    const fields = buildParamFields({
      fast: { type: "int", default: 10, label: "快线", min: 2, max: 60, step: 1 },
      ratio: { type: "float", default: 0.5, min: 0, max: 1 },
      enabled: { type: "boolean", default: true },
      mode: { type: "enum", default: "a", options: ["a", "b"] },
      note: { type: "string", default: "", description: "说明" },
    });
    expect(fields.map((item) => item.key)).toEqual(["fast", "ratio", "enabled", "mode", "note"]);
    expect(fields[0]).toMatchObject({
      label: "快线",
      type: "int",
      defaultValue: 10,
      min: 2,
      max: 60,
      step: 1,
    });
    expect(fields[1].type).toBe("float");
    expect(fields[2].type).toBe("bool");
    expect(fields[3].type).toBe("enum");
    expect(fields[3].options).toEqual([
      { label: "a", value: "a" },
      { label: "b", value: "b" },
    ]);
    expect(fields[4].description).toBe("说明");
  });

  it("非对象项忽略；risk 命名空间不渲染", () => {
    const fields = buildParamFields({
      fast: 10,
      ratio: 1.5,
      note: "x",
      flag: true,
      risk: { max_symbol_margin_pct: "0.30" },
    });
    expect(fields).toEqual([]);
  });

  it("type 别名与 options 对象写法", () => {
    expect(normalizeParamType("integer")).toBe("int");
    expect(normalizeParamType("double")).toBe("float");
    expect(normalizeParamType("choice")).toBe("enum");
    expect(normalizeParamOptions({ a: "甲", b: "乙" })).toEqual([
      { label: "甲", value: "a" },
      { label: "乙", value: "b" },
    ]);
  });
});

describe("参数提交值与校验", () => {
  const fields = buildParamFields({
    fast: { type: "int", default: 10, label: "快线", min: 2, max: 20 },
    mode: { type: "enum", default: "a", options: ["a", "b"] },
  });

  it("以版本 params 为基底，保留 risk 等非 schema 键", () => {
    const values = buildParamValues(
      fields,
      { fast: 8, risk: { max_symbol_margin_pct: "0.30" } },
      { fast: 12 },
    );
    expect(values.fast).toBe(12);
    expect(values.risk).toEqual({ max_symbol_margin_pct: "0.30" });
    expect(values.mode).toBe("a");
  });

  it("未填时回落 schema 默认值", () => {
    expect(buildParamValues(fields, {}, {}).fast).toBe(10);
  });

  it("整数/范围/枚举/必填校验", () => {
    expect(validateParamValues(fields, { fast: 12, mode: "a" })).toBeNull();
    expect(validateParamValues(fields, { fast: 2.5, mode: "a" })).toContain("必须是整数");
    expect(validateParamValues(fields, { fast: 1, mode: "a" })).toContain("不能小于 2");
    expect(validateParamValues(fields, { fast: 21, mode: "a" })).toContain("不能大于 20");
    expect(validateParamValues(fields, { fast: 10, mode: "c" })).toContain("不在可选范围");
    expect(validateParamValues(buildParamFields({ note: { type: "string", default: "" } }), { note: " " })).toContain(
      "请填写",
    );
  });
});


describe("R-24 自定义策略参数定义行 → PARAM_SCHEMA", () => {
  function draft(patch: Partial<ParamDefinitionDraft>): ParamDefinitionDraft {
    return {
      key: "",
      label: "",
      type: "int",
      defaultValue: "",
      min: "",
      max: "",
      options: "",
      ...patch,
    };
  }

  it("结构化生成 schema：类型/默认值/范围/枚举选项，并转成只显示 label 的表单", () => {
    const result = buildParamSchema([
      draft({ key: "fast_window", label: "快线周期", defaultValue: "10", min: "2", max: "60" }),
      draft({ key: "ratio", label: "仓位比例", type: "float", defaultValue: "0.5", min: "0", max: "1" }),
      draft({ key: "enabled", label: "启用过滤", type: "bool", defaultValue: "true" }),
      draft({ key: "mode", label: "模式", type: "enum", defaultValue: "trend", options: "trend, range" }),
      draft({ key: "note", label: "备注", type: "string", defaultValue: "x" }),
    ]);
    expect(result.error).toBeNull();
    expect(result.schema.fast_window).toEqual({
      type: "int",
      label: "快线周期",
      default: 10,
      min: 2,
      max: 60,
    });
    expect(result.schema.ratio).toMatchObject({ type: "float", default: 0.5 });
    expect(result.schema.enabled).toMatchObject({ type: "bool", default: true });
    expect(result.schema.mode).toMatchObject({ type: "enum", options: ["trend", "range"] });
    expect(result.schema.note).toMatchObject({ type: "string", default: "x" });

    const fields = buildParamFields(result.schema);
    expect(fields.map((item) => item.label)).toEqual([
      "快线周期",
      "仓位比例",
      "启用过滤",
      "模式",
      "备注",
    ]);
    expect(fields[0].key).toBe("fast_window");
  });

  it("缺显示名称给中文提示（新建路径强制 label，参数表单不回退 key）", () => {
    const result = buildParamSchema([draft({ key: "fast_window", label: " " })]);
    expect(result.schema).toEqual({});
    expect(result.error).toContain("请填写显示名称");
  });

  it("变量名非法/重复/保留键都给中文提示", () => {
    expect(buildParamSchema([draft({ key: "1bad", label: "甲" })]).error).toContain("不合法");
    expect(
      buildParamSchema([
        draft({ key: "fast", label: "甲" }),
        draft({ key: "fast", label: "乙" }),
      ]).error,
    ).toContain("重复");
    expect(buildParamSchema([draft({ key: "risk", label: "风控" })]).error).toContain("保留键");
  });

  it("默认值/范围/枚举校验失败给中文提示", () => {
    expect(
      buildParamSchema([draft({ key: "fast", label: "快线", defaultValue: "1.5" })]).error,
    ).toContain("必须是整数");
    expect(
      buildParamSchema([
        draft({ key: "fast", label: "快线", min: "20", max: "10" }),
      ]).error,
    ).toContain("最小值不能大于最大值");
    expect(
      buildParamSchema([draft({ key: "mode", label: "模式", type: "enum", options: "" })]).error,
    ).toContain("至少需要一个选项");
    expect(
      buildParamSchema([
        draft({ key: "mode", label: "模式", type: "enum", defaultValue: "x", options: "a, b" }),
      ]).error,
    ).toContain("不在选项中");
  });
});
