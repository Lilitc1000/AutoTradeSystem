/** W-MA-E 账号运行态/切换 E2E 的账号域 mock。
 *
 *  只 mock 账号/用户/对账读取与切换写接口；登录与 /api/auth/status 仍走真实后端。
 *  账号页刷新会同时触发顶栏 store 的 /api/accounts，因此必须按 owner 口径返回，
 *  否则 admin 会话会把播种账号混进“我的账号”断言。
 */
import type { Page } from "@playwright/test";

export type RuntimeState = "ACTIVE" | "RETAINED" | "IDLE";
export type RetainedReason = "POSITION" | "PROTECTIVE" | "PENDING" | "OPEN_ORDERS";

export interface MockMe {
  id: number;
  username: string;
  role: "admin" | "user";
}

export interface MockUser {
  id: number;
  username: string;
  role?: "admin" | "user";
  status?: "active" | "disabled";
}

export interface MockTradeAccount {
  id: number;
  owner_id: number;
  name: string;
  broker_id: string;
  environment: "LIVE" | "SIM" | "UNKNOWN";
  effective_environment: "LIVE" | "SIM";
  environment_warning: string | null;
  ctp_session_profile: "STANDARD" | "SIMNOW_7X24";
  user_id: string;
  app_id: string;
  md_front: string;
  trade_front: string;
  is_active: boolean;
  runtime_state: RuntimeState;
  retained_reasons: RetainedReason[];
  runtime_state_available: boolean;
  has_auth_code: boolean;
  last_test_ok: boolean | null;
  last_test_at: string | null;
  last_test_msg: string | null;
  created_at: string;
}

export type MockAccountInput = Partial<Omit<MockTradeAccount, "id" | "name">> & {
  id: number;
  name: string;
};

export function mockAccount(input: MockAccountInput): MockTradeAccount {
  return {
    // 0 = 由 installAccountsMock 按当前 /me.id 补齐，避免测试用例误写 owner。
    owner_id: 0,
    broker_id: "9999",
    environment: "SIM",
    effective_environment: "SIM",
    environment_warning: null,
    ctp_session_profile: "STANDARD",
    user_id: `e2e-mock-${input.id}`,
    app_id: "simnow_client_test",
    md_front: "tcp://127.0.0.1:1",
    trade_front: "tcp://127.0.0.1:1",
    is_active: false,
    runtime_state: "IDLE",
    retained_reasons: [],
    runtime_state_available: true,
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: "2026-11-14T00:00:00",
    ...input,
  };
}

export interface MockPreflight {
  current_account_id: number | null;
  target_account_id: number;
  active_instances: { instance_id: string; status: string }[];
  current_positions_count: number;
  current_orders_count: number;
  current_protective_count: number;
  current_pending_count: number;
  positions_available: boolean;
  orders_available: boolean;
  protective_available: boolean;
  pending_available: boolean;
  retained_after_switch: boolean;
  retained_reasons: RetainedReason[];
  projected_md_sessions: number;
  capacity_ok: boolean;
  blocked_reason: string | null;
}

export interface ActivateMockResult {
  changed?: boolean;
  draining_instance_ids?: string[];
  stopped_instance_ids?: string[];
  retained_previous_ids?: number[];
}

export interface InstallAccountsMockOptions {
  me: MockMe;
  accounts: MockAccountInput[];
  users?: MockUser[];
  /** 所有目标账号共用的预检覆盖。 */
  preflight?: Partial<MockPreflight>;
  /** 按目标账号 id 覆盖预检（优先级高于 preflight）。 */
  preflightByAccountId?: Record<number, Partial<MockPreflight>>;
  /** activate 响应额外字段（draining_instance_ids / retained_previous_ids 等）。 */
  activateResult?: ActivateMockResult;
}

export interface ActivateRequest {
  id: number;
  body: Record<string, unknown> | null;
}

export interface AccountsMockHandle {
  state: { accounts: MockTradeAccount[] };
  activateRequests: ActivateRequest[];
  preflightRequests: number[];
}

export async function installAccountsMock(
  page: Page,
  options: InstallAccountsMockOptions,
): Promise<AccountsMockHandle> {
  const me = options.me;
  const state = {
    accounts: options.accounts.map((item) =>
      mockAccount({ ...item, owner_id: item.owner_id ? item.owner_id : me.id }),
    ),
  };
  const activateRequests: ActivateRequest[] = [];
  const preflightRequests: number[] = [];
  const users = options.users ?? [{ id: me.id, username: me.username, role: me.role }];

  await page.route(/\/api\/auth\/me$/, (route) =>
    route.fulfill({ json: { id: me.id, username: me.username, role: me.role } }),
  );

  await page.route(/\/api\/users$/, (route) => route.fulfill({ json: { users } }));

  // 对账卡：admin 会话会自动请求；返回空聚合，避免真实后端数据干扰。
  await page.route(/\/api\/trading\/reconciliation(\?.*)?$/, (route) =>
    route.fulfill({
      json: { ok: true, status: "ready", checked_at: new Date().toISOString(), diffs: [], accounts: {} },
    }),
  );

  await page.route(/\/api\/accounts(\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const ownerId = new URL(route.request().url()).searchParams.get("owner_id");
    const rows =
      ownerId === null
        ? state.accounts.filter((item) => item.owner_id === me.id)
        : state.accounts.filter((item) => item.owner_id === Number(ownerId));
    return route.fulfill({ json: { accounts: rows } });
  });

  await page.route(/\/api\/accounts\/\d+\/switch-preflight$/, (route) => {
    const id = Number(new URL(route.request().url()).pathname.split("/")[3]);
    preflightRequests.push(id);
    const currentAccountId =
      state.accounts.find((item) => item.is_active && item.owner_id === me.id)?.id ?? null;
    const base: MockPreflight = {
      current_account_id: currentAccountId,
      target_account_id: id,
      active_instances: [],
      current_positions_count: 0,
      current_orders_count: 0,
      current_protective_count: 0,
      current_pending_count: 0,
      positions_available: true,
      orders_available: true,
      protective_available: true,
      pending_available: true,
      retained_after_switch: false,
      retained_reasons: [],
      projected_md_sessions: 1,
      capacity_ok: true,
      blocked_reason: null,
    };
    return route.fulfill({
      json: {
        ...base,
        ...(options.preflight ?? {}),
        ...(options.preflightByAccountId?.[id] ?? {}),
        target_account_id: id,
      },
    });
  });

  await page.route(/\/api\/accounts\/\d+\/activate$/, async (route) => {
    const id = Number(new URL(route.request().url()).pathname.split("/")[3]);
    const body = (route.request().postDataJSON() as Record<string, unknown> | null) ?? null;
    activateRequests.push({ id, body });
    const target = state.accounts.find((item) => item.id === id);
    if (!target) return route.fulfill({ status: 404, json: { detail: "账号不存在" } });

    const result = options.activateResult ?? {};
    const retainedIds = result.retained_previous_ids ?? [];
    state.accounts = state.accounts.map((item) => {
      if (item.id === id) {
        return { ...item, is_active: true, runtime_state: "ACTIVE", retained_reasons: [] };
      }
      if (item.owner_id === target.owner_id && item.is_active) {
        return retainedIds.includes(item.id)
          ? { ...item, is_active: false, runtime_state: "RETAINED" }
          : { ...item, is_active: false, runtime_state: "IDLE" };
      }
      return item;
    });
    const activated = state.accounts.find((item) => item.id === id)!;
    return route.fulfill({
      json: { ...activated, changed: true, ...result },
    });
  });

  return { state, activateRequests, preflightRequests };
}
