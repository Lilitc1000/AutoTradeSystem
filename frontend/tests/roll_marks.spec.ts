/** 换月联动标记纯函数（设计 §14.4）：终态归类、文案与深链。 */
import { describe, expect, it } from "vitest";
import {
  isActiveRollStatus,
  isRunningRollStatus,
  rollCostText,
  rollMarkKind,
  rollsPath,
} from "../src/lib/roll_marks";

describe("换月标记状态归类", () => {
  it("终态不显示迁移中标记，未知状态也不伪造", () => {
    for (const status of ["COMPLETED", "CANCELLED", "MANUAL_REQUIRED", "PRECHECK_BLOCKED", "NEW_UNKNOWN"]) {
      expect(isActiveRollStatus(status)).toBe(false);
    }
  });

  it("等待执行 bar 为待移仓，执行链为移仓中", () => {
    for (const status of ["DETECTED", "PRECHECK_OK", "WAITING_EXEC_BAR", "RETRY_WAIT"]) {
      expect(isActiveRollStatus(status)).toBe(true);
      expect(isRunningRollStatus(status)).toBe(false);
      expect(rollMarkKind(status)).toBe("PENDING");
    }
    for (const status of ["CLOSE_SUBMITTED", "OPEN_PARTIAL", "PROTECTIVE_REBUILDING"]) {
      expect(rollMarkKind(status)).toBe("ROLLING");
    }
  });
});

describe("换月成本与深链", () => {
  it("NOT_APPLICABLE/缺失显示不适用，不按 0 处理", () => {
    expect(rollCostText("NOT_APPLICABLE")).toBe("不适用");
    expect(rollCostText(null)).toBe("不适用");
    expect(rollCostText("")).toBe("不适用");
    expect(rollCostText("12.34")).toBe("12.34");
  });

  it("plan_id 深链做 URL 编码", () => {
    expect(rollsPath(null)).toBe("/rolls");
    expect(rollsPath("roll a/b")).toBe("/rolls?plan_id=roll%20a%2Fb");
  });
});
