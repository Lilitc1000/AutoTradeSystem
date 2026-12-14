/** 保护单创建弹窗宽度（U-15）：内容型/表单档统一引用 --modal-w-md。 */

import { flushPromises, mount } from "@vue/test-utils";
import { NInputNumber, NMessageProvider } from "naive-ui";
import { afterEach, describe, expect, it, vi } from "vitest";
import ProtectiveOrderModal from "../src/components/ProtectiveOrderModal.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

async function settle(): Promise<void> {
  await flushPromises();
  await new Promise((resolve) => setTimeout(resolve, 0));
  await flushPromises();
}

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("保护单弹窗宽度（U-15）", () => {
  it("使用 --modal-w-md 与视口上限令牌", async () => {
    vi.stubGlobal("ResizeObserver", ResizeObserverStub);
    mount(
      {
        components: { ProtectiveOrderModal, NMessageProvider },
        template: `<n-message-provider>
          <ProtectiveOrderModal :show="true" :account-id="1" :positions="[]" :instruments="[]" />
        </n-message-provider>`,
      },
      { attachTo: document.body },
    );
    await settle();

    const modal = document.body.querySelector<HTMLElement>('[style*="--modal-w-md"]');
    expect(modal).not.toBeNull();
    expect(modal?.getAttribute("style")).toContain("var(--modal-viewport-cap)");
  });
});

describe("保护单弹窗无持仓阻断", () => {
  it("无持仓时创建按钮禁用，并给出可恢复的用户提示", async () => {
    vi.stubGlobal("ResizeObserver", ResizeObserverStub);
    const wrapper = mount(
      {
        components: { ProtectiveOrderModal, NMessageProvider },
        template: `<n-message-provider>
          <ProtectiveOrderModal :show="true" :account-id="1" :positions="[]" :instruments="[]" />
        </n-message-provider>`,
      },
      { attachTo: document.body },
    );
    await settle();

    expect(document.body.querySelector('[data-testid="protective-no-position"]')).not.toBeNull();
    const submit = document.body.querySelector<HTMLButtonElement>(
      '[data-testid="protective-submit"]',
    );
    expect(submit).not.toBeNull();
    expect(submit?.disabled).toBe(true);
    expect(submit?.getAttribute("title")).toBe(
      "当前账号没有可保护持仓，请先在行情页开仓",
    );

    // 价格输入展示千分位，但解析回数字，提交载荷不受影响。
    const priceInput = wrapper
      .findAllComponents(NInputNumber)
      .find((item) => item.attributes("data-testid") === "protective-price")!;
    const format = priceInput.props("format") as (value: number | null) => string;
    const parse = priceInput.props("parse") as (text: string) => number | null;
    expect(format(2900)).toBe("2,900");
    expect(parse("2,900")).toBe(2900);
  });
});
