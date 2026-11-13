/** P2-05 时间展示纯函数：柜台时间原样、缺失“未知”、不换算。 */

import { describe, expect, it } from "vitest";
import {
  brokerOrderTime,
  brokerTradeTime,
  localReceiveTime,
  UNKNOWN_TIME_TEXT,
} from "../src/lib/time_display";

describe("P2-05 时间展示", () => {
  it("柜台订单时间 = TradingDay + InsertTime 原样拼接", () => {
    expect(brokerOrderTime("09:30:00", "20261114")).toBe("20261114 09:30:00");
    // 只有一半时展示可得的另一半，不做日期推断
    expect(brokerOrderTime("09:30:00", null)).toBe("09:30:00");
    expect(brokerOrderTime(null, "20261114")).toBe("20261114");
    expect(brokerOrderTime("", "  ")).toBe(UNKNOWN_TIME_TEXT);
    expect(brokerOrderTime(null, null)).toBe(UNKNOWN_TIME_TEXT);
  });

  it("柜台成交时间去 T/时区后缀后原样展示，不换算时钟", () => {
    const raw = "2026-11-10T09:01:20+00:00";
    // 若做时区换算，Asia/Shanghai 会变成 17:01；这里必须仍是 09:01。
    expect(brokerTradeTime(raw)).toBe("2026-11-10 09:01:20");
    expect(brokerTradeTime("2026-11-10T09:01")).toBe("2026-11-10 09:01");
    expect(brokerTradeTime("09:01:20")).toBe("09:01:20");
    expect(brokerTradeTime(null)).toBe(UNKNOWN_TIME_TEXT);
  });

  it("本地接收时间缺失显示未知；非法字符串原样返回", () => {
    expect(localReceiveTime(null)).toBe(UNKNOWN_TIME_TEXT);
    expect(localReceiveTime("   ")).toBe(UNKNOWN_TIME_TEXT);
    expect(localReceiveTime("not-a-time")).toBe("not-a-time");
    // 无时区 ISO 按本地时间展示，便于组件测试稳定
    expect(localReceiveTime("2026-11-14T01:02:03")).toBe("2026-11-14 01:02");
    expect(localReceiveTime("2026-11-14T01:02:03", { seconds: true })).toBe(
      "2026-11-14 01:02:03",
    );
  });
});
