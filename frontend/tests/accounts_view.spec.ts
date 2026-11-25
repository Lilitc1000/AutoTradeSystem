/** AccountsView 表单集成：CTP 服务窗口默认值/编辑回填/提交与 422 中文错误（F80-D）。
 *
 *  只覆盖组件与 API 载荷衔接；真实下拉交互由 tests/e2e/accounts.spec.ts 覆盖。
 *  Naive UI 依赖 ResizeObserver，jsdom 未实现，需在测试前补桩。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider, NSelect } from "naive-ui";
import { createPinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TradeAccountView } from "../src/api/accounts";
import AccountsView from "../src/views/AccountsView.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

type FetchCall = { url: string; method: string; body: unknown };

const account: TradeAccountView = {
  id: 7,
  owner_id: 1,
  name: "旧账号",
  broker_id: "9999",
  environment: "SIM",
  effective_environment: "SIM",
  environment_warning: null,
  ctp_session_profile: "SIMNOW_7X24",
  user_id: "user7",
  app_id: "simnow_client_test",
  md_front: "tcp://md",
  trade_front: "tcp://trade",
  is_active: false,
  has_auth_code: true,
  last_test_ok: null,
  last_test_at: null,
  last_test_msg: null,
  created_at: "2026-11-13T00:00:00",
};

let calls: FetchCall[] = [];
let saveResponse: () => Response;

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** 模拟“柜台连接测试无响应”：只由 AbortSignal 中断。 */
function hangingFetch(init?: RequestInit): Promise<Response> {
  return new Promise((_resolve, reject) => {
    const signal = init?.signal;
    if (!signal) return;
    const abort = () => reject(new DOMException("Aborted", "AbortError"));
    if (signal.aborted) abort();
    else signal.addEventListener("abort", abort, { once: true });
  });
}

function mountView() {
  return mount(
    {
      components: { AccountsView, NMessageProvider },
      template: `<n-message-provider><AccountsView /></n-message-provider>`,
    },
    { global: { plugins: [createPinia()] } },
  );
}

async function fillRequired(wrapper: ReturnType<typeof mountView>): Promise<void> {
  await wrapper.get('[data-testid="account-name"] input').setValue("新账号");
  await wrapper.get('[data-testid="account-user-id"] input').setValue("user8");
  await wrapper.get('[data-testid="account-password"] input').setValue("pass123");
}

function mdSessionSelect(wrapper: ReturnType<typeof mountView>) {
  return wrapper
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === "account-ctp-session-select")!;
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  calls = [];
  saveResponse = () => jsonResponse({ ...account, id: 8 });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      calls.push({
        url,
        method,
        body: init?.body ? JSON.parse(String(init.body)) : null,
      });
      if (method === "GET") return jsonResponse({ accounts: [account] });
      return saveResponse();
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("AccountsView：CTP 服务窗口", () => {
  it("新建默认 STANDARD，提交时携带枚举", async () => {
    const wrapper = mountView();
    await flushPromises();

    await wrapper.get('[data-testid="account-create"]').trigger("click");
    expect(mdSessionSelect(wrapper).props("value")).toBe("STANDARD");
    expect(wrapper.get('[data-testid="account-ctp-session-hint"]').text()).toContain(
      "不改变交易环境",
    );

    await fillRequired(wrapper);
    await wrapper.get('[data-testid="account-save"]').trigger("click");
    await flushPromises();

    const create = calls.find((call) => call.method === "POST");
    expect(create?.body).toMatchObject({ ctp_session_profile: "STANDARD" });
  });

  it("编辑回填当前值，并可改为 SIMNOW_7X24 提交", async () => {
    const wrapper = mountView();
    await flushPromises();

    await wrapper.get('[data-testid="account-edit"]').trigger("click");
    const select = mdSessionSelect(wrapper);
    expect(select.props("value")).toBe("SIMNOW_7X24");

    select.vm.$emit("update:value", "SIMNOW_7X24");
    await flushPromises();
    await wrapper.get('[data-testid="account-save"]').trigger("click");
    await flushPromises();

    const update = calls.find((call) => call.method === "PUT");
    expect(update?.url).toBe("/api/accounts/7");
    expect(update?.body).toMatchObject({ ctp_session_profile: "SIMNOW_7X24" });
    expect(update?.body).not.toHaveProperty("environment");
  });

  it("编辑可改为 DAY_ONLY 提交", async () => {
    const wrapper = mountView();
    await flushPromises();

    await wrapper.get('[data-testid="account-edit"]').trigger("click");
    const select = mdSessionSelect(wrapper);
    select.vm.$emit("update:value", "DAY_ONLY");
    await flushPromises();
    await wrapper.get('[data-testid="account-save"]').trigger("click");
    await flushPromises();

    const update = calls.find((call) => call.method === "PUT");
    expect(update?.body).toMatchObject({ ctp_session_profile: "DAY_ONLY" });
  });

  it("422 非法 CTP 服务窗口显示中文说明，不展示 API 原文", async () => {
    saveResponse = () =>
      jsonResponse(
        {
          detail: [
            {
              loc: ["body", "ctp_session_profile"],
              msg: "Input should be 'STANDARD', 'DAY_ONLY' or 'SIMNOW_7X24'",
              type: "literal_error",
            },
          ],
        },
        422,
      );
    const wrapper = mountView();
    await flushPromises();

    await wrapper.get('[data-testid="account-edit"]').trigger("click");
    await wrapper.get('[data-testid="account-save"]').trigger("click");
    await flushPromises();

    const alert = wrapper.get('[data-testid="accounts-error"]');
    expect(alert.text()).toContain("CTP 服务窗口只能选择");
    expect(alert.text()).not.toContain("Input should be");
    expect(alert.text()).not.toContain("API /");
  });
});

describe("AccountsView 连接测试取消（U-07）", () => {
  it("测试中可取消等待：中断请求、无错误提示、按钮恢复", async () => {
    const signals: AbortSignal[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (String(url).endsWith("/test")) {
          if (init?.signal) signals.push(init.signal);
          return hangingFetch(init);
        }
        return Promise.resolve(jsonResponse({ accounts: [account] }));
      }),
    );

    const wrapper = mountView();
    await flushPromises();

    await wrapper.get('[data-testid="account-test"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="account-test-cancel"]').exists()).toBe(true);

    await wrapper.get('[data-testid="account-test-cancel"]').trigger("click");
    await flushPromises();
    await flushPromises();

    expect(signals[0]?.aborted).toBe(true);
    expect(wrapper.find('[data-testid="account-test-cancel"]').exists()).toBe(false);
    // 取消不是失败：不渲染持久错误，只给瞬时提示。
    expect(wrapper.find('[data-testid="accounts-error"]').exists()).toBe(false);
  });
});

describe("AccountsView 表单字段纵向堆叠（U-15）", () => {
  it("交易前置的说明位于控件下方同一 .field-stack，760 下不被并排挤压", async () => {
    const wrapper = mountView();
    await flushPromises();

    await wrapper.get('[data-testid="account-create"]').trigger("click");

    const input = wrapper.get('[data-testid="account-trade-front"]');
    const stack = input.element.parentElement;
    expect(stack?.classList.contains("field-stack")).toBe(true);
    // 控件与 hint 是兄弟节点（纵向），不是 n-form-item 默认的横向并排。
    expect(input.element.nextElementSibling?.classList.contains("form-hint")).toBe(true);
    expect(stack?.querySelector(".form-hint")?.textContent).toContain("7x24");
  });
});

describe("AccountsView 账号列表行化（P2-17）", () => {
  it("每个账号渲染为一行（名称/环境/服务窗口/测试结果/操作），不再嵌套卡片", async () => {
    const wrapper = mountView();
    await flushPromises();

    const rows = wrapper.findAll('[data-testid="account-row"]');
    expect(rows).toHaveLength(1);
    expect(wrapper.find('[data-testid="account-card"]').exists()).toBe(false);

    const row = rows[0];
    expect(row.text()).toContain("旧账号");
    expect(row.find('[data-testid="account-state"]').exists()).toBe(true);
    expect(row.find('[data-testid="account-env-tag"]').exists()).toBe(true);
    expect(row.find('[data-testid="account-ctp-session"]').text()).toContain("服务窗口");
    expect(row.text()).toContain("测试结果");
    expect(row.text()).toContain("未测试");
    expect(row.find('[data-testid="account-test"]').exists()).toBe(true);
    expect(row.find('[data-testid="account-edit"]').exists()).toBe(true);
    // 行容器内不再为单个账号套 n-card
    expect(row.findAll(".n-card")).toHaveLength(0);
  });
});
