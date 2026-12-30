/** 挂单 Tab 单测共享 fixture：活动单行与 ResizeObserver 替身。 */

import type { Order } from "../../src/api/types";

export class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

export function openOrderFixture(overrides: Partial<Order> = {}): Order {
  return {
    id: 1,
    order_id: "o-1",
    instance_id: "manual",
    signal_id: null,
    contract: "rb2701",
    symbol: "rb",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price_type: "LIMIT",
    limit_price: "3000",
    status: "SUBMITTED",
    filled_quantity: "0",
    avg_fill_price: null,
    reject_reason: null,
    broker_insert_time: "09:30:00",
    broker_trading_day: "20261114",
    local_received_at: "2026-11-14T01:02:03",
    created_at: "2026-11-14T01:02:03",
    updated_at: "2026-11-14T01:02:03",
    ...overrides,
  };
}
