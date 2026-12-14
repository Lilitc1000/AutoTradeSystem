/** 用户可见状态文案（B-016 / D-16-2）：PENDING 不再直接展示。 */

import { describe, expect, it } from "vitest";
import {
  BACKTEST_PENDING_TEXT,
  PENDING_SIGNAL_TEXT,
  backtestStatusLabel,
  humanizePendingText,
  orderDirectionLabel,
  orderOffsetLabel,
  orderStatusLabel,
  pendingSignalLabel,
  severityLabel,
  strategyInstanceStatusLabel,
  strategyTypeLabel,
} from "../src/lib/status_text";

describe("PENDING 用户文案", () => {
  it("策略/信号/订单 PENDING 显示待执行信号，其他状态原样", () => {
    expect(pendingSignalLabel("PENDING")).toBe("待执行信号");
    expect(PENDING_SIGNAL_TEXT).toBe("待执行信号");
    expect(pendingSignalLabel("FILLED")).toBe("FILLED");
  });

  it("回测任务 PENDING 显示排队中（D-16-2=A），其余状态中文（S-09）", () => {
    expect(backtestStatusLabel("PENDING")).toBe("排队中");
    expect(BACKTEST_PENDING_TEXT).toBe("排队中");
    expect(backtestStatusLabel("RUNNING")).toBe("运行中");
    expect(backtestStatusLabel("SUCCEEDED")).toBe("已完成");
    expect(backtestStatusLabel("FAILED")).toBe("失败");
    expect(backtestStatusLabel("CANCELLED")).toBe("已取消");
  });

  it("策略实例状态显示中文（S-08）", () => {
    expect(strategyInstanceStatusLabel("RUNNING")).toBe("运行中");
    expect(strategyInstanceStatusLabel("STARTING")).toBe("启动中");
    expect(strategyInstanceStatusLabel("RECOVERING")).toBe("恢复中");
    expect(strategyInstanceStatusLabel("STOPPED")).toBe("已停止");
    expect(strategyInstanceStatusLabel("FAILED")).toBe("失败");
    expect(strategyInstanceStatusLabel("SOMETHING_NEW")).toBe("SOMETHING_NEW");
  });

  it("策略类型不直接展示 USER 等枚举（U-14）", () => {
    expect(strategyTypeLabel("USER")).toBe("用户策略");
    expect(strategyTypeLabel("SYSTEM")).toBe("系统策略");
    expect(strategyTypeLabel("BUILTIN")).toBe("系统策略");
    expect(strategyTypeLabel("SOMETHING_NEW")).toBe("SOMETHING_NEW");
  });

  it("日志自由文本中的 PENDING token 统一替换", () => {
    expect(humanizePendingText("PENDING 信号已取消")).toBe("待执行信号已取消");
    expect(humanizePendingText("PENDING信号已取消")).toBe("待执行信号已取消");
    expect(humanizePendingText("no pending here")).toBe("no pending here");
    expect(humanizePendingText(null)).toBe("");
  });

  it("订单状态机 PENDING 显示待报（S-01，与信号/回测区分）", () => {
    expect(orderStatusLabel("PENDING")).toBe("待报");
    expect(orderStatusLabel("SUBMITTED")).toBe("已报");
    expect(orderStatusLabel("PARTIAL")).toBe("部分成交");
    expect(orderStatusLabel("FILLED")).toBe("已成交");
    expect(orderStatusLabel("CANCELLED")).toBe("已撤销");
    expect(orderStatusLabel("REJECTED")).toBe("已拒绝");
    // 未知状态原样返回（后端新增状态时不吞信息）
    expect(orderStatusLabel("SOMETHING_NEW")).toBe("SOMETHING_NEW");
  });

  it("方向与开平文案覆盖全部值", () => {
    expect(orderDirectionLabel("LONG")).toBe("多");
    expect(orderDirectionLabel("SHORT")).toBe("空");
    expect(orderOffsetLabel("OPEN")).toBe("开仓");
    expect(orderOffsetLabel("CLOSE")).toBe("平仓");
    expect(orderOffsetLabel("CLOSE_TODAY")).toBe("平今");
    expect(orderOffsetLabel("CLOSE_YESTERDAY")).toBe("平昨");
  });

  it("风险严重度不裸出英文枚举", () => {
    expect(severityLabel("CRITICAL")).toBe("严重");
    expect(severityLabel("HIGH")).toBe("警告");
    expect(severityLabel("MEDIUM")).toBe("中等");
    expect(severityLabel("LOW")).toBe("提示");
    expect(severityLabel("INFO")).toBe("信息");
    expect(severityLabel("OTHER")).toBe("未知（OTHER）");
    expect(severityLabel(null)).toBe("—");
  });
});
