/** 策略参数 schema → 表单（S-09/R-03）：解析、默认值合并、校验。 */

import { describe, expect, it } from "vitest";
import {
  buildParamFields,
  buildParamValues,
  normalizeParamOptions,
  normalizeParamType,
  validateParamValues,
} from "../src/lib/paramsSchema";

describe("参数 schema 解析", () => {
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

  it("裸默认值按类型推断；risk 命名空间不渲染", () => {
    const fields = buildParamFields({
      fast: 10,
      ratio: 1.5,
      note: "x",
      flag: true,
      risk: { max_symbol_margin_pct: "0.30" },
    });
    expect(fields.map((item) => [item.key, item.type])).toEqual([
      ["fast", "int"],
      ["ratio", "float"],
      ["note", "string"],
      ["flag", "bool"],
    ]);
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
