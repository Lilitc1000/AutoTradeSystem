/** 保护单 API 契约：换月迁移字段（设计 §8/§14.4）必须原样透传给前端。 */

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  protectiveOrdersApi,
  type ProtectiveOrderView,
} from "../src/api/protective_orders";

function view(overrides: Partial<ProtectiveOrderView> = {}): ProtectiveOrderView {
  return {
    id: 1,
    protective_id: "po-old",
    owner_id: 1,
    account_id: 2,
    instance_id: null,
    parent_order_id: null,
    roll_plan_id: null,
    roll_source_protective_id: null,
    contract: "rb2701",
    symbol: "rb",
    position_direction: "LONG",
    kind: "STOP_LOSS",
    trigger_price: "3000",
    trigger_when: "LTE",
    quantity: "1",
    trailing_mode: "NONE",
    trail_distance: null,
    trail_reference: null,
    oco_group: null,
    status: "ARMED",
    created_by: "roll",
    triggered_at: null,
    executed_order_id: null,
    error: null,
    created_at: "2026-11-21T09:00:00+08:00",
    updated_at: "2026-11-21T09:00:00+08:00",
    ...overrides,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("保护单 API 换月字段", () => {
  it("list 原样返回 roll_plan_id / roll_source_protective_id", async () => {
    const rows = [
      view(),
      view({
        id: 2,
        protective_id: "po-new",
        contract: "rb2705",
        roll_plan_id: "roll-abc",
        roll_source_protective_id: "po-old",
      }),
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ protective_orders: rows }), {
            status: 200,
          }),
      ),
    );

    const resp = await protectiveOrdersApi.list({ account_id: 2 });
    expect(
      resp.protective_orders.map((row) => [
        row.roll_plan_id,
        row.roll_source_protective_id,
      ]),
    ).toEqual([
      [null, null],
      ["roll-abc", "po-old"],
    ]);
  });
});

describe("保护单 list 服务端筛选参数", () => {
  it("kind 与 oco_group 编码进 query；status/page/limit 保持原样", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return new Response(JSON.stringify({ protective_orders: [], total: 0 }), {
          status: 200,
        });
      }),
    );

    await protectiveOrdersApi.list({
      account_id: 7,
      status: "ARMED",
      kind: "TAKE_PROFIT",
      oco_group: "oco/组 1",
      page: 2,
      limit: 50,
    });

    expect(calls).toHaveLength(1);
    const params = new URL(calls[0], "http://localhost").searchParams;
    expect(params.get("account_id")).toBe("7");
    expect(params.get("status")).toBe("ARMED");
    expect(params.get("kind")).toBe("TAKE_PROFIT");
    expect(params.get("oco_group")).toBe("oco/组 1");
    expect(params.get("page")).toBe("2");
    expect(params.get("limit")).toBe("50");
  });
});
