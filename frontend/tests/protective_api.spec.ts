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
