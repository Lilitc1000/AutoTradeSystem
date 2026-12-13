/** 时间展示纯函数：柜台原样、成交 UTC 转本地、缺失“未知”。 */

import { describe, expect, it } from "vitest";
import {
  brokerOrderTime,
  brokerTradeTime,
  localReceiveTime,
  UNKNOWN_TIME_TEXT,
} from "../src/lib/time_display";

describe("时间展示", () => {
  it("柜台订单时间 = TradingDay + InsertTime 原样拼接", () => {
    expect(brokerOrderTime("09:30:00", "20261114")).toBe("20261114 09:30:00");
    // 只有一半时展示可得的另一半，不做日期推断
    expect(brokerOrderTime("09:30:00", null)).toBe("09:30:00");
    expect(brokerOrderTime(null, "20261114")).toBe("20261114");
    expect(brokerOrderTime("", "  ")).toBe(UNKNOWN_TIME_TEXT);
    expect(brokerOrderTime(null, null)).toBe(UNKNOWN_TIME_TEXT);
  });

  it("带时区成交时间按浏览器本地时区展示；naive bar/时间原样", () => {
    // DB 订单/成交 ts 是 UTC aware；CST 下 09:01Z 必须显示为 17:01。
    expect(brokerTradeTime("2026-11-10T09:01:20+00:00")).toBe("2026-11-10 17:01:20");
    expect(brokerTradeTime("2026-11-10T09:01:20+08:00")).toBe("2026-11-10 09:01:20");
    // K 线 bar ts 是 naive 本地墙钟，不能再次换算。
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
