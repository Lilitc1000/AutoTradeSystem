/** 单测共享挂载：Pinia 激活、auth 预置与 NMessageProvider 包裹。
 *
 *  各 spec 的 `mountView` 在数据/stub 预置上语义不同，故保留具名局部变体；
 *  这里只收敛完全相同的挂载骨架，避免把不同前置条件硬合并。
 */

import { mount, type GlobalMountOptions } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia, type Pinia } from "pinia";
import { defineComponent, h, type Component } from "vue";
import type { AuthUser } from "../../src/api/auth";
import { useAuthStore } from "../../src/stores/auth";

export interface MountWithProvidersOptions {
  /** 已激活的 Pinia；缺省新建并设为 active。 */
  pinia?: Pinia;
  /** 挂载前写入的 auth 用户；缺省不改动。 */
  user?: AuthUser;
  attachTo?: HTMLElement;
  /** 直接传给目标组件的 props（替代各 spec 模板里的字面量 prop）。 */
  props?: Record<string, unknown>;
  /** 追加的 global 选项（router mocks/stubs 等）；plugins 会与 pinia 合并。 */
  global?: GlobalMountOptions;
}

/** 新建 Pinia 并设为 active（等价于各 spec 手写的两行）。 */
export function createTestPinia(): Pinia {
  const pinia = createPinia();
  setActivePinia(pinia);
  return pinia;
}

/** 预置 auth 用户（`id/username/role` 由调用方决定）。 */
function _setTestUser(user: AuthUser): void {
  useAuthStore().user = user;
}

/** 用 NMessageProvider 包裹目标组件挂载；与各 spec 原模板行为一致。 */
export function mountWithProviders(
  component: Component,
  options: MountWithProvidersOptions = {},
): ReturnType<typeof mount> {
  const pinia = options.pinia ?? createTestPinia();
  if (options.user) _setTestUser(options.user);
  const Host = defineComponent({
    name: "TestMessageHost",
    setup() {
      return () => h(NMessageProvider, null, { default: () => h(component, options.props) });
    },
  });
  const global: GlobalMountOptions = {
    ...options.global,
    plugins: [pinia, ...(options.global?.plugins ?? [])],
  };
  return mount(Host, {
    attachTo: options.attachTo,
    global,
  });
}
