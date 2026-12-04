/** 回测报告 meta 展示（R-11.12）：周期推导、换月三态、历史缺失不显示 `-`/0 冒充。 */

import { describe, expect, it } from "vitest";
import { LEGACY_META_TEXT, buildReportMeta } from "../src/features/backtest";

describe("buildReportMeta 周期", () => {
  it("内置新报告使用真实执行/信号周期", () => {
    const meta = buildReportMeta(
      {
        execution_interval: "60m",
        signal_intervals: ["60m"],
        execution_interval_applicable: true,
        signal_intervals_applicable: true,
      },
      { isBuiltin: true, intervalMinutes: 60 },
    );
    expect(meta.timeframe.executionText).toBe("60m");
    expect(meta.timeframe.signalIntervalsText).toBe("60m");
    expect(meta.timeframe.executionApplicable).toBe(true);
  });

  it("内置历史任务缺周期字段时由 interval_minutes 推导", () => {
    const meta = buildReportMeta({}, { isBuiltin: true, intervalMinutes: 1440 });
    expect(meta.timeframe.executionText).toBe("day");
    expect(meta.timeframe.signalIntervalsText).toBe("day");
  });

  it("用户/IR 历史任务缺周期字段显示「不适用」，原因由 note 统一说明", () => {
    const meta = buildReportMeta({}, { isBuiltin: false, intervalMinutes: 1440 });
    expect(LEGACY_META_TEXT).toBe("不适用");
    expect(meta.timeframe.executionText).toBe(LEGACY_META_TEXT);
    expect(meta.timeframe.signalIntervalsText).toBe(LEGACY_META_TEXT);
    expect(meta.timeframe.executionText).not.toBe("-");
    expect(meta.roll.detailText).toContain("历史任务未记录");
  });

  it("applicable=false 时不使用后端遗留值冒充真实周期", () => {
    const meta = buildReportMeta(
      {
        execution_interval: "1m",
        signal_intervals: ["15m"],
        execution_interval_applicable: false,
        signal_intervals_applicable: false,
      },
      { isBuiltin: false, intervalMinutes: 15 },
    );
    expect(meta.timeframe.executionText).toBe(LEGACY_META_TEXT);
    expect(meta.timeframe.signalIntervalsText).toBe(LEGACY_META_TEXT);
  });
});

describe("buildReportMeta 换月三态", () => {
  it("APPLIED 真实事件显示次数与已执行数", () => {
    const meta = buildReportMeta(
      {
        roll_count: 4,
        roll_executed_count: 3,
        roll_applicable: true,
        roll_status: "APPLIED",
        roll_reason: "",
      },
      { isBuiltin: true, intervalMinutes: 1440 },
    );
    expect(meta.roll.shortText).toBe("4");
    expect(meta.roll.detailText).toContain("已执行 3 次");
    expect(meta.roll.applicable).toBe(true);
  });

  it("APPLIED/NO_EVENT_IN_RANGE 显示「区间内无换月」而不是 0", () => {
    const meta = buildReportMeta(
      {
        roll_count: 0,
        roll_applicable: true,
        roll_status: "APPLIED",
        roll_reason: "NO_EVENT_IN_RANGE",
      },
      { isBuiltin: true, intervalMinutes: 1440 },
    );
    expect(meta.roll.shortText).toBe("区间内无换月");
    expect(meta.roll.shortText).not.toBe("0");
  });

  it("UNAVAILABLE/NO_ROLL_DATA 显示「无换月数据」", () => {
    const meta = buildReportMeta(
      {
        roll_count: 0,
        roll_applicable: false,
        roll_status: "UNAVAILABLE",
        roll_reason: "NO_ROLL_DATA",
      },
      { isBuiltin: false, intervalMinutes: 1 },
    );
    expect(meta.roll.shortText).toBe("无换月数据");
    expect(meta.roll.applicable).toBe(false);
  });

  it("NOT_APPLICABLE/NO_EVENT_DATA 显示「不适用」", () => {
    const meta = buildReportMeta(
      {
        roll_count: 0,
        roll_applicable: false,
        roll_status: "NOT_APPLICABLE",
        roll_reason: "NO_EVENT_DATA",
      },
      { isBuiltin: false, intervalMinutes: 1 },
    );
    expect(meta.roll.shortText).toBe("不适用");
    expect(meta.roll.detailText).toContain("没有换月事件数据");
  });

  it("ROLL_DISABLED 归入「不适用」并解释换月关闭", () => {
    const meta = buildReportMeta(
      {
        roll_count: 0,
        roll_applicable: false,
        roll_status: "NOT_APPLICABLE",
        roll_reason: "ROLL_DISABLED",
      },
      { isBuiltin: false, intervalMinutes: 1 },
    );
    expect(meta.roll.shortText).toBe("不适用");
    expect(meta.roll.detailText).toContain("已关闭换月");
  });
});

describe("buildReportMeta 历史报告 fallback", () => {
  it("旧报告只有 roll_count：显示次数并标注历史未记录适用性", () => {
    const meta = buildReportMeta(
      { roll_count: 0 },
      { isBuiltin: false, intervalMinutes: 1440 },
    );
    expect(meta.roll.legacy).toBe(true);
    expect(meta.roll.shortText).toBe("0（历史任务未记录适用性）");
    expect(meta.roll.shortText).not.toBe("0");
  });

  it("旧报告连 roll_count 都没有：显示「不适用」，原因只说明一次", () => {
    const meta = buildReportMeta({}, { isBuiltin: false, intervalMinutes: 1440 });
    expect(meta.roll.legacy).toBe(true);
    expect(meta.roll.shortText).toBe(LEGACY_META_TEXT);
    const texts = [
      meta.timeframe.executionText,
      meta.timeframe.signalIntervalsText,
      meta.roll.shortText,
      meta.roll.detailText,
    ].join(" ");
    expect(texts).not.toContain("-");
  });
});
