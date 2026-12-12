/** /rolls 换月详情 mock：cost_profiles_screenshots 与 market_bar_source_screenshots 共用。
 *
 *  两个截图 spec 原本各抄一份 accounts/plan/legs/events/risks 路由；这里只合并
 *  完全一致的响应骨架，账号显示名、plan_id、保护单 id 由调用方注入，断言仍留在各 spec。
 */

import type { Page, Route } from "@playwright/test";

export const ROLL_ACCOUNT_ID = 9001;

export interface RollsDetailMockOptions {
  accountName: string;
  accountUserId: string;
  planId: string;
  protectiveId: string;
}

export function rollLegFixture(
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    leg_group: "STRATEGY",
    leg_type: "CLOSE_OLD",
    seq: 1,
    contract: "rb2701",
    direction: "LONG",
    quantity: "2",
    filled_qty: "0",
    status: "PENDING",
    protective_id: null,
    cost_basis_source: "NOT_APPLICABLE",
    cost_basis_price: "NOT_APPLICABLE",
    error: null,
    ...overrides,
  };
}

export async function installRollsDetailMock(
  page: Page,
  options: RollsDetailMockOptions,
): Promise<void> {
  const resp = await page.request.get("/api/auth/me");
  const myId = resp.ok() ? (((await resp.json()) as { id?: number | null }).id ?? null) : null;

  await page.route("**/api/accounts*", (route: Route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/accounts" || route.request().method() !== "GET") {
      return route.continue();
    }
    return route.fulfill({
      json: {
        accounts: [
          {
            id: ROLL_ACCOUNT_ID,
            owner_id: myId,
            name: options.accountName,
            broker_id: "9999",
            user_id: options.accountUserId,
            md_front: "tcp://127.0.0.1:1",
            trade_front: "tcp://127.0.0.1:1",
            is_active: true,
          },
        ],
      },
    });
  });

  const plan = {
    plan_id: options.planId,
    owner_id: myId ?? 1,
    account_id: ROLL_ACCOUNT_ID,
    symbol: "rb",
    old_contract: "rb2701",
    new_contract: "rb2705",
    direction: "LONG",
    trigger_source: "validated_event",
    status: "MANUAL_REQUIRED",
    ownership_kind: "STRATEGY",
    planned_qty: "2",
    strategy_qty: "2",
    manual_qty: "0",
    external_qty: "0",
    cost_unknown_qty: "0",
    reduced_qty: "0",
    close_filled: "0",
    open_filled: "0",
    cost_basis_source: "OWNERSHIP",
    cost_basis_price: "3000",
    event_ts: "2026-01-15T16:30:00",
    decision_ts: "2026-01-15T16:30:00",
    target_exec_bar_ts: "2026-01-16T09:00:00",
    detected_at: "2026-01-15T16:30:05",
    started_at: null,
    finished_at: null,
    attempts: 0,
    last_error: "COST_UNKNOWN",
  };

  await page.route("**/api/rolls**", (route: Route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path === "/api/rolls" && req.method() === "GET") {
      return route.fulfill({ json: { rolls: [plan], account_id: ROLL_ACCOUNT_ID } });
    }
    if (path === `/api/rolls/${options.planId}` && req.method() === "GET") {
      return route.fulfill({
        json: {
          ...plan,
          legs: [
            rollLegFixture({
              status: "FILLED",
              filled_qty: "2",
              cost_basis_source: "OWNERSHIP",
              cost_basis_price: "3000",
            }),
            rollLegFixture({ leg_type: "OPEN_NEW", seq: 2, contract: "rb2705", filled_qty: "0" }),
            rollLegFixture({
              leg_type: "PROTECTIVE_REBUILD",
              seq: 3,
              contract: "rb2705",
              quantity: "2",
              protective_id: options.protectiveId,
            }),
          ],
          events: [
            {
              action: "roll.detected",
              actor: "system",
              detail: { plan_id: options.planId, reason: "validated_event" },
              created_at: "2026-01-15T16:30:05",
            },
            {
              action: "roll.manual_required",
              actor: "system",
              detail: { reason: "PROTECTIVE_PRICE_INVALID" },
              created_at: "2026-01-16T09:00:02",
            },
          ],
          risks: [
            {
              rule: "ROLL_MANUAL_REQUIRED",
              severity: "HIGH",
              detail: { reason: "PROTECTIVE_PRICE_INVALID" },
              created_at: "2026-01-16T09:00:02",
            },
            {
              rule: "ROLL_REDUCED_BY_POSITION_LIMIT",
              severity: "MEDIUM",
              detail: { reason: "ROLL_REDUCED_BY_POSITION_LIMIT" },
              created_at: "2026-01-16T09:00:03",
            },
          ],
        },
      });
    }
    return route.continue();
  });
}
