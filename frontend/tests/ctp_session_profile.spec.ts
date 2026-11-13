/** 账号 CTP 服务窗口 profile（F80-D）：归一化、中文标签与说明。 */

import { describe, expect, it } from "vitest";
import {
  DEFAULT_CTP_SESSION_PROFILE,
  CTP_SESSION_PROFILE_OPTIONS,
  ctpSessionProfileDescription,
  ctpSessionProfileLabel,
  normalizeCtpSessionProfile,
} from "../src/lib/ctpSessionProfile";

describe("账号 CTP 服务窗口：归一化与展示", () => {
  it("默认 STANDARD；大小写/空白归一化", () => {
    expect(DEFAULT_CTP_SESSION_PROFILE).toBe("STANDARD");
    expect(normalizeCtpSessionProfile(" simnow_7x24 ")).toBe("SIMNOW_7X24");
    expect(normalizeCtpSessionProfile("STANDARD")).toBe("STANDARD");
    expect(normalizeCtpSessionProfile(null)).toBe("STANDARD");
    expect(normalizeCtpSessionProfile(undefined)).toBe("STANDARD");
  });

  it("后端脏值/旧响应缺失一律兜底 STANDARD，不把未知值带入表单", () => {
    expect(normalizeCtpSessionProfile("PAPER")).toBe("STANDARD");
    expect(normalizeCtpSessionProfile("")).toBe("STANDARD");
  });

  it("下拉选项覆盖两个合法枚举，且默认项排第一", () => {
    expect(CTP_SESSION_PROFILE_OPTIONS.map((option) => option.value)).toEqual([
      "STANDARD",
      "SIMNOW_7X24",
    ]);
    expect(CTP_SESSION_PROFILE_OPTIONS[0].label).toBe("标准日盘/夜盘");
    expect(CTP_SESSION_PROFILE_OPTIONS[1].label).toBe("SimNow 7×24（16:00–次日 09:00）");
  });

  it("中文标签与时段说明", () => {
    expect(ctpSessionProfileLabel("STANDARD")).toBe("标准日盘/夜盘");
    expect(ctpSessionProfileLabel("SIMNOW_7X24")).toBe("SimNow 7×24（16:00–次日 09:00）");
    expect(ctpSessionProfileLabel("unknown")).toBe("标准日盘/夜盘");
    expect(ctpSessionProfileDescription("SIMNOW_7X24")).toContain("16:00");
    expect(ctpSessionProfileDescription("SIMNOW_7X24")).toContain("交易连接");
    expect(ctpSessionProfileDescription("STANDARD")).toContain("日盘/夜盘");
  });
});
