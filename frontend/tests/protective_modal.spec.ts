/** 保护单创建弹窗宽度（U-15）：内容型/表单档统一引用 --modal-w-md。 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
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
