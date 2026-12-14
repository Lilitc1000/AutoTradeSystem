/** R-25 账号认证开关（auth_required）前端行为。
 *
 *  - 新建默认开启（SimNow 口径），关闭后清空 SimNow 预填值、允许空 AppID/AuthCode；
 *  - 编辑回显开关；NSight 式账号（false + 空值）保存不 422；
 *  - false→true 且库内无认证码时提示补填（后端也会 422）；
 *  - 卡片标签「凭证要求：必填/可选」，旧响应缺失按 true 兜底。
 *
 *  Naive UI 依赖 ResizeObserver，jsdom 未实现，测试前补桩。
 */

import { flushPromises } from "@vue/test-utils";
import { NSwitch } from "naive-ui";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TradeAccountView } from "../src/api/accounts";
import {
  authRequiredFormHint,
  authRequiredLabel,
  authRequiredTagType,
  normalizeAuthRequired,
} from "../src/lib/accountAuth";
import AccountsView from "../src/features/account/AccountsView.vue";
import { jsonResponse } from "./helpers/http";
import { mountWithProviders } from "./helpers/mount";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

type FetchCall = { url: string; method: string; body: unknown };

const simAccount: TradeAccountView = {
  id: 7,
  owner_id: 1,
  name: "SimNow 账号",
  broker_id: "9999",
  environment: "SIM",
  effective_environment: "SIM",
  environment_warning: null,
  ctp_session_profile: "STANDARD",
  user_id: "user7",
  app_id: "simnow_client_test",
  md_front: "tcp://md",
  trade_front: "tcp://trade",
  is_active: false,
  runtime_state: "IDLE",
  has_auth_code: true,
  last_test_ok: null,
  last_test_at: null,
  last_test_msg: null,
  created_at: "2026-11-13T00:00:00",
};

/** NSight 式账号：关闭认证、AppID/AuthCode 均为空。 */
const nsightAccount: TradeAccountView = {
  ...simAccount,
  id: 1458,
  name: "NSight 1458",
  user_id: "user1458",
  auth_required: false,
  app_id: "",
  has_auth_code: false,
};

let accounts: TradeAccountView[] = [];
let calls: FetchCall[] = [];

function mountAccountsAuthRequiredView() {
  return mountWithProviders(AccountsView);
}

async function fillRequired(wrapper: ReturnType<typeof mountAccountsAuthRequiredView>): Promise<void> {
  await wrapper.get('[data-testid="account-name"] input').setValue("新账号");
  await wrapper.get('[data-testid="account-user-id"] input').setValue("user8");
  await wrapper.get('[data-testid="account-password"] input').setValue("pass123");
}

function authSwitch(wrapper: ReturnType<typeof mountAccountsAuthRequiredView>) {
  return wrapper.getComponent(NSwitch);
}

async function setAuthRequired(
  wrapper: ReturnType<typeof mountAccountsAuthRequiredView>,
  value: boolean,
): Promise<void> {
  authSwitch(wrapper).vm.$emit("update:value", value);
  await flushPromises();
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  accounts = [simAccount];
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      calls.push({
        url,
        method,
        body: init?.body ? JSON.parse(String(init.body)) : null,
      });
      if (method === "GET") return jsonResponse({ accounts });
      return jsonResponse({ ...accounts[0], id: 8 });
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("账号认证开关纯函数", () => {
  it("缺失/脏值按 true 兜底，只有显式 false 才可选", () => {
    expect(normalizeAuthRequired(undefined)).toBe(true);
    expect(normalizeAuthRequired(null)).toBe(true);
    expect(normalizeAuthRequired(true)).toBe(true);
    expect(normalizeAuthRequired(false)).toBe(false);
    expect(authRequiredLabel(false)).toBe("凭证要求：可选");
    expect(authRequiredLabel(undefined)).toBe("凭证要求：必填");
    expect(authRequiredTagType(false)).toBe("default");
    expect(authRequiredFormHint(false)).toContain("可为空");
  });
});

describe("AccountsView：认证开关（R-25）", () => {
  it("新建默认开启；关闭后清空 SimNow 预填并允许空 AppID/AuthCode 提交", async () => {
    const wrapper = mountAccountsAuthRequiredView();
    await flushPromises();

    await wrapper.get('[data-testid="account-create"]').trigger("click");
    expect(authSwitch(wrapper).props("value")).toBe(true);
    expect(wrapper.get('[data-testid="account-auth-required-hint"]').text()).toContain(
      "必填",
    );

    await setAuthRequired(wrapper, false);
    expect(authSwitch(wrapper).props("value")).toBe(false);
    expect((wrapper.get('[data-testid="account-app-id"] input').element as HTMLInputElement).value).toBe("");
    expect(
      (wrapper.get('[data-testid="account-auth-code"] input').element as HTMLInputElement).value,
    ).toBe("");
    expect(wrapper.get('[data-testid="account-auth-required-hint"]').text()).toContain(
      "可为空",
    );

    await fillRequired(wrapper);
    await wrapper.get('[data-testid="account-save"]').trigger("click");
    await flushPromises();

    const create = calls.find((call) => call.method === "POST");
    expect(create?.body).toMatchObject({
      auth_required: false,
      app_id: "",
      auth_code: "",
    });
    expect(wrapper.find('[data-testid="accounts-error"]').exists()).toBe(false);
  });

  it("新建保持认证时缺 AppID/AuthCode 给出中文提示且不提交", async () => {
    const wrapper = mountAccountsAuthRequiredView();
    await flushPromises();

    await wrapper.get('[data-testid="account-create"]').trigger("click");
    await fillRequired(wrapper);
    await wrapper.get('[data-testid="account-auth-code"] input').setValue("");
    await wrapper.get('[data-testid="account-app-id"] input').setValue("");
    await wrapper.get('[data-testid="account-save"]').trigger("click");
    await flushPromises();

    const alert = wrapper.get('[data-testid="accounts-error"]').text();
    expect(alert).toContain("请填写");
    expect(alert).toContain("认证码");
    expect(alert).toContain("AppID");
    expect(calls.some((call) => call.method === "POST")).toBe(false);
  });

  it("列表卡片展示「凭证要求：必填/可选」，旧响应缺字段按必填兜底", async () => {
    accounts = [simAccount, nsightAccount];
    const wrapper = mountAccountsAuthRequiredView();
    await flushPromises();

    const tags = wrapper.findAll('[data-testid="account-auth-required-tag"]');
    expect(tags[0].text()).toBe("凭证要求：必填");
    expect(tags[0].attributes("data-auth-required")).toBe("true");
    expect(tags[1].text()).toBe("凭证要求：可选");
    expect(tags[1].attributes("data-auth-required")).toBe("false");
  });

  it("编辑 NSight 账号回显关闭状态，保存带 auth_required=false 且不 422", async () => {
    accounts = [nsightAccount];
    const wrapper = mountAccountsAuthRequiredView();
    await flushPromises();

    await wrapper.get('[data-testid="account-edit"]').trigger("click");
    expect(authSwitch(wrapper).props("value")).toBe(false);

    await wrapper.get('[data-testid="account-save"]').trigger("click");
    await flushPromises();

    const update = calls.find((call) => call.method === "PUT");
    expect(update?.url).toBe("/api/accounts/1458");
    expect(update?.body).toMatchObject({ auth_required: false, app_id: "" });
    // 认证码留空 = 不修改：不得发送空串触发后端 422。
    expect(update?.body).not.toHaveProperty("auth_code");
    expect(wrapper.find('[data-testid="accounts-error"]').exists()).toBe(false);
  });

  it("编辑 false→true 且库内无认证码：提示补填，不发送请求", async () => {
    accounts = [nsightAccount];
    const wrapper = mountAccountsAuthRequiredView();
    await flushPromises();

    await wrapper.get('[data-testid="account-edit"]').trigger("click");
    await setAuthRequired(wrapper, true);
    await wrapper.get('[data-testid="account-save"]').trigger("click");
    await flushPromises();

    const alert = wrapper.get('[data-testid="accounts-error"]').text();
    expect(alert).toContain("认证码");
    expect(alert).toContain("AppID");
    expect(calls.some((call) => call.method === "PUT")).toBe(false);
  });
});
