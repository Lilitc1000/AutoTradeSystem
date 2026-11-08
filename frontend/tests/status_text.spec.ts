/** 用户可见状态文案（B-016 / D-16-2）：PENDING 不再直接展示。 */

import { describe, expect, it } from "vitest";
import {
  BACKTEST_PENDING_TEXT,
  PENDING_SIGNAL_TEXT,
  backtestStatusLabel,
  humanizePendingText,
  pendingSignalLabel,
} from "../src/lib/status_text";

describe("PENDING 用户文案", () => {
  it("策略/信号/订单 PENDING 显示待执行信号，其他状态原样", () => {
    expect(pendingSignalLabel("PENDING")).toBe("待执行信号");
    expect(PENDING_SIGNAL_TEXT).toBe("待执行信号");
    expect(pendingSignalLabel("FILLED")).toBe("FILLED");
  });

  it("回测任务 PENDING 显示排队中（D-16-2=A）", () => {
    expect(backtestStatusLabel("PENDING")).toBe("排队中");
    expect(BACKTEST_PENDING_TEXT).toBe("排队中");
    expect(backtestStatusLabel("RUNNING")).toBe("RUNNING");
  });

  it("日志自由文本中的 PENDING token 统一替换", () => {
    expect(humanizePendingText("PENDING 信号已取消")).toBe("待执行信号 信号已取消");
    expect(humanizePendingText("no pending here")).toBe("no pending here");
    expect(humanizePendingText(null)).toBe("");
  });
});
