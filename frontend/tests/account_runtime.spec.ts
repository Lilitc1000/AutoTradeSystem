/** W-MA-E 账号运行态展示：runtime_state / retained_reasons 的中文映射（纯函数）。 */

import { describe, expect, it } from "vitest";
import {
  accountStateDisplay,
  retainedReasonHint,
  retainedReasonsText,
} from "../src/lib/accountUsage";

type Row = {
  is_active: boolean;
  runtime_state: "ACTIVE" | "RETAINED" | "IDLE";
  retained_reasons: string[] | null;
  runtime_state_available: boolean | null;
};

function row(overrides: Partial<Row>): Row {
  return {
    is_active: false,
    runtime_state: "IDLE",
    retained_reasons: null,
    runtime_state_available: true,
    ...overrides,
  };
}

describe("retainedReasonsText", () => {
  it("四类来源译成中文并用顿号连接", () => {
    expect(
      retainedReasonsText(["POSITION", "PROTECTIVE", "PENDING", "OPEN_ORDERS"]),
    ).toBe("持仓、保护单、待执行信号、未完成委托");
  });

  it("去重且未知枚举兜底为“其他敞口”，不向用户暴露英文", () => {
    expect(retainedReasonsText(["POSITION", "POSITION", "SOMETHING_NEW"])).toBe(
      "持仓、其他敞口",
    );
  });

  it("空/缺失返回空串（调用方不渲染空行）", () => {
    expect(retainedReasonsText(null)).toBe("");
    expect(retainedReasonsText(undefined)).toBe("");
    expect(retainedReasonsText([])).toBe("");
  });
});

describe("accountStateDisplay", () => {
  it("RETAINED 优先展示“保护中”，不因非 active 显示未激活", () => {
    expect(accountStateDisplay(row({ runtime_state: "RETAINED" }), "inactive")).toEqual({
      label: "保护中",
      tagType: "warning",
    });
  });

  it("RETAINED 优先于 active：有敞口的账号切换后仍显示保护中", () => {
    expect(
      accountStateDisplay(
        row({ runtime_state: "RETAINED", is_active: true }),
        "active",
      ),
    ).toEqual({
      label: "保护中",
      tagType: "warning",
    });
  });

  it("active + IDLE（刚激活、runtime 未同步）显示使用中，不显示未激活", () => {
    expect(
      accountStateDisplay(
        row({ runtime_state: "IDLE", is_active: true }),
        "active",
      ),
    ).toEqual({
      label: "使用中",
      tagType: "success",
    });
  });

  it("IDLE 展示未激活（保持既有 E2E 文案）", () => {
    expect(accountStateDisplay(row({ runtime_state: "IDLE" }), "inactive")).toEqual({
      label: "未激活",
      tagType: "default",
    });
  });

  it("ACTIVE 仍按 owner 归属区分使用中/其他用户/归属未知", () => {
    const active = row({ runtime_state: "ACTIVE", is_active: true });
    expect(accountStateDisplay(active, "active")).toEqual({
      label: "使用中",
      tagType: "success",
    });
    expect(accountStateDisplay(active, "other")).toEqual({
      label: "其他用户使用中",
      tagType: "info",
    });
    expect(accountStateDisplay(active, "unknown")).toEqual({
      label: "归属未知，请刷新",
      tagType: "warning",
    });
  });
});

describe("retainedReasonHint", () => {
  it("RETAINED 展示保护原因", () => {
    expect(
      retainedReasonHint(
        row({ runtime_state: "RETAINED", retained_reasons: ["POSITION", "OPEN_ORDERS"] }),
      ),
    ).toBe("保护原因：持仓、未完成委托");
  });

  it("判定不可用且原因为空时说明“保守展示”", () => {
    expect(
      retainedReasonHint(
        row({ runtime_state: "RETAINED", runtime_state_available: false }),
      ),
    ).toContain("运行态判定暂不可用");
  });

  it("非 RETAINED 不渲染原因行", () => {
    expect(retainedReasonHint(row({ runtime_state: "IDLE" }))).toBeNull();
    expect(retainedReasonHint(row({ runtime_state: "ACTIVE", is_active: true }))).toBeNull();
  });
});
