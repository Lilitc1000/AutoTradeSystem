/** 保护单 API：止损/止盈/移动止损，owner/account 隔离。 */

export type ProtectiveKind = "STOP_LOSS" | "TAKE_PROFIT";
export type ProtectiveStatus =
  | "ARMED"
  | "TRIGGERED"
  | "EXECUTING"
  | "FILLED"
  | "CANCELLED"
  | "REJECTED";
export type TrailingMode = "NONE" | "TICKS" | "PERCENT";

export interface ProtectiveOrderView {
  id: number;
  protective_id: string;
  owner_id: number;
  account_id: number;
  instance_id: string | null;
  parent_order_id: string | null;
  contract: string;
  symbol: string;
  position_direction: "LONG" | "SHORT";
  kind: ProtectiveKind;
  trigger_price: string;
  trigger_when: "LTE" | "GTE";
  quantity: string;
  trailing_mode: TrailingMode | "ATR";
  trail_distance: string | null;
  trail_reference: string | null;
  oco_group: string | null;
  status: ProtectiveStatus;
  created_by: string;
  triggered_at: string | null;
  executed_order_id: string | null;
  error: string | null;
  created_at: string;
  updated_at: string;
}

export interface ProtectiveCreatePayload {
  account_id: number;
  contract: string;
  symbol?: string;
  position_direction: "LONG" | "SHORT";
  kind: ProtectiveKind;
  trigger_price: string;
  quantity: string;
  instance_id?: string | null;
  parent_order_id?: string | null;
  trailing_mode?: TrailingMode;
  trail_distance?: string | null;
  oco_group?: string | null;
}

export interface ProtectivePatchPayload {
  trigger_price?: string;
  quantity?: string;
  trailing_mode?: TrailingMode;
  trail_distance?: string | null;
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`/api/protective-orders${path}`, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    const detail = await resp.text();
    let message = `API ${path} -> ${resp.status}: ${detail.slice(0, 200)}`;
    try {
      const parsed = JSON.parse(detail) as { detail?: unknown };
      if (typeof parsed.detail === "string") message = parsed.detail;
    } catch {
      // keep raw detail
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export const protectiveOrdersApi = {
  list: (params?: { account_id?: number; status?: string }) => {
    const query = new URLSearchParams();
    if (params?.account_id != null) query.set("account_id", String(params.account_id));
    if (params?.status) query.set("status", params.status);
    const suffix = query.toString() ? `?${query.toString()}` : "";
    return req<{ protective_orders: ProtectiveOrderView[] }>("GET", suffix);
  },
  create: (payload: ProtectiveCreatePayload) =>
    req<ProtectiveOrderView>("POST", "", payload),
  update: (id: number, payload: ProtectivePatchPayload) =>
    req<ProtectiveOrderView>("PATCH", `/${id}`, payload),
  cancel: (id: number) => req<ProtectiveOrderView>("POST", `/${id}/cancel`),
};
