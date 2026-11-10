/** 当前挂单改价/改量纯函数（W12-A/S-01 · C05）：
 *  入口条件（manual + PENDING/SUBMITTED + LIMIT）与“只发变化字段”的 payload 构造。 */

import { describe, expect, it } from "vitest";
import { buildAmendPayload, canAmendOrder } from "../src/lib/order";

const MANUAL_LIMIT = {
  instance_id: "manual",
  status: "PENDING",
  price_type: "LIMIT",
};

describe("canAmendOrder 改单入口", () => {
  it("manual + PENDING/SUBMITTED + LIMIT 可改", () => {
    expect(canAmendOrder(MANUAL_LIMIT)).toBe(true);
    expect(canAmendOrder({ ...MANUAL_LIMIT, status: "SUBMITTED" })).toBe(true);
  });

  it("PARTIAL / 终态不可改（先撤单）", () => {
    expect(canAmendOrder({ ...MANUAL_LIMIT, status: "PARTIAL" })).toBe(false);
    expect(canAmendOrder({ ...MANUAL_LIMIT, status: "FILLED" })).toBe(false);
    expect(canAmendOrder({ ...MANUAL_LIMIT, status: "CANCELLED" })).toBe(false);
    expect(canAmendOrder({ ...MANUAL_LIMIT, status: "REJECTED" })).toBe(false);
  });

  it("策略单只允许撤单", () => {
    expect(canAmendOrder({ ...MANUAL_LIMIT, instance_id: "sma-1" })).toBe(false);
  });

  it("市价单不可改价（后端 AMEND_PRICE_TYPE）", () => {
    expect(canAmendOrder({ ...MANUAL_LIMIT, price_type: "MARKET" })).toBe(false);
  });
});

describe("buildAmendPayload", () => {
  const order = { quantity: "3", limit_price: "3000" };

  it("只改价：只带 limit_price（字符串保精度）", () => {
    expect(buildAmendPayload(order, 3010.5, 3)).toEqual({ limit_price: "3010.5" });
  });

  it("只改量：只带 quantity（目标总量，不是增量）", () => {
    expect(buildAmendPayload(order, 3000, 5)).toEqual({ quantity: 5 });
  });

  it("同时改价改量：两个字段都带", () => {
    expect(buildAmendPayload(order, 2999, 2)).toEqual({ limit_price: "2999", quantity: 2 });
  });

  it("无变化返回 null（前端拦截，避免 422 AMEND_NO_CHANGE）", () => {
    expect(buildAmendPayload(order, 3000, 3)).toBeNull();
  });

  it("无效价格/数量被忽略；全部无效时返回 null", () => {
    expect(buildAmendPayload(order, null, 4)).toEqual({ quantity: 4 });
    expect(buildAmendPayload(order, 0, 3.5)).toBeNull();
    expect(buildAmendPayload({ quantity: "2", limit_price: null }, 3000, 2)).toEqual({
      limit_price: "3000",
    });
  });
});
