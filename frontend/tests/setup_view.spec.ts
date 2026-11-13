/** F-107 Setup 防重复：Enter 连按只提交一次；弱口令在前端被拒绝（不发请求）。 */

import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const authMock = vi.hoisted(() => ({
  setup: vi.fn<(u: string, p: string, c: string) => Promise<void>>(),
}));
const routerPush = vi.hoisted(() => vi.fn());

vi.mock("../src/stores/auth", () => ({
  useAuthStore: () => authMock,
}));

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: routerPush }),
}));

import SetupView from "../src/views/SetupView.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function inputs(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAll("input");
}

async function fill(
  wrapper: ReturnType<typeof mount>,
  username: string,
  password: string,
  confirm: string,
): Promise<void> {
  const all = inputs(wrapper);
  await all[0].setValue(username);
  await all[1].setValue(password);
  await all[2].setValue(confirm);
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  authMock.setup.mockReset();
  routerPush.mockReset();
});

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("SetupView 提交防重复（F-107）", () => {
  it("确认密码框 Enter 连按在请求未返回前只提交一次", async () => {
    let resolveSetup!: () => void;
    authMock.setup.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveSetup = resolve;
        }),
    );
    const wrapper = mount(SetupView, { attachTo: document.body });
    await fill(wrapper, "admin", "password8", "password8");
    const confirm = inputs(wrapper)[2];

    // 同一 tick 连按：第二次必须被 in-flight guard 挡住
    const first = confirm.trigger("keyup.enter");
    const second = confirm.trigger("keyup.enter");
    await Promise.all([first, second]);

    expect(authMock.setup).toHaveBeenCalledTimes(1);
    expect(authMock.setup).toHaveBeenCalledWith("admin", "password8", "password8");

    resolveSetup();
    await flushPromises();
    wrapper.unmount();
  });

  it("弱口令时 Enter 直接调用 submit 也被 valid 复核拒绝，不发请求", async () => {
    const wrapper = mount(SetupView, { attachTo: document.body });
    await fill(wrapper, "admin", "short", "short");

    await inputs(wrapper)[2].trigger("keyup.enter");
    await flushPromises();

    expect(authMock.setup).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("密码至少 8 位");
    wrapper.unmount();
  });

  it("两次密码不一致时同样在前端拒绝", async () => {
    const wrapper = mount(SetupView, { attachTo: document.body });
    await fill(wrapper, "admin", "password8", "password9");

    await inputs(wrapper)[2].trigger("keyup.enter");
    await flushPromises();

    expect(authMock.setup).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("两次输入的密码不一致");
    wrapper.unmount();
  });
});
