/** 鉴权 store：会话状态 + 引导探活 / 登录 / 首启建号 / 登出。
 *  cookie 由服务端管理——这里只存用户信息与探活结果。
 *
 *  W12-B1-C01：owner 判定依赖 `/me.id`。login/bootstrap 响应不含 id，成功后
 *  补一次 `/me`；该补取必须有超时（≤5s），否则登录按钮会永久 loading，
 *  bootstrap 也会卡在 `ready=false`。失败时保留 login 摘要并暴露 meStatus/meError，
 *  由 UI 提示“账号归属未知，请重试”。
 *
 *  S-12 登出竞态：logout 必须作废在途 `/me`（序号 + abort）。否则迟到的 /me
 *  会把 user 写回，路由守卫随后又认为已登录——用户看到“已退出但仍在业务页”。
 */

import { defineStore } from "pinia";
import { ref } from "vue";
import { authApi, type AuthUser } from "../api/auth";

export type MeStatus = "idle" | "loading" | "ready" | "error";

/** /me 补取超时：必须短于用户可接受的登录等待，避免按钮永久 loading。 */
const ME_TIMEOUT_MS = 5000;

export const useAuthStore = defineStore("auth", () => {
  const user = ref<AuthUser | null>(null);
  const needsSetup = ref(false);
  const ready = ref(false);
  const error = ref<string | null>(null);
  /** /me 补取状态：error 时 user.id 可能为 null（归属未知），需用户重试。 */
  const meStatus = ref<MeStatus>("idle");
  const meError = ref<string | null>(null);
  /** /me 请求序号：logout/新请求递增，旧响应一律丢弃。 */
  let _meSeq = 0;
  let _meAbort: AbortController | null = null;

  /** 作废当前 /me：序号递增 + abort，迟到响应不得回写用户态。 */
  function _invalidateMe() {
    _meSeq += 1;
    _meAbort?.abort();
    _meAbort = null;
  }

  /** login/bootstrap 响应不含 id：补一次 /me 供 owner 判定与作用域频道订阅。
   *  超时/失败不阻断登录——保留 summary 用户态，id 维持 null 并暴露可重试状态。
   *  返回 false 表示本次请求已被新请求/登出作废，调用方不得据此改用户态。 */
  async function _hydrateMe(): Promise<boolean> {
    const seq = ++_meSeq;
    _meAbort?.abort();
    const controller = new AbortController();
    _meAbort = controller;
    meStatus.value = "loading";
    meError.value = null;
    const timer = setTimeout(() => controller.abort(), ME_TIMEOUT_MS);
    try {
      const me = await authApi.me(controller.signal);
      if (seq !== _meSeq) return false;
      user.value = me;
      meStatus.value = "ready";
      return true;
    } catch (e) {
      if (seq !== _meSeq) return false;
      meStatus.value = "error";
      meError.value = controller.signal.aborted
        ? "获取当前用户超时，请重试"
        : e instanceof Error
          ? e.message
          : String(e);
      return false;
    } finally {
      clearTimeout(timer);
      if (_meAbort === controller) _meAbort = null;
    }
  }

  /** 归属未知时由 UI 调用：重新拉 /me，成功后交易上下文自动恢复。 */
  async function retryMe(): Promise<void> {
    if (user.value === null) return;
    await _hydrateMe();
  }

  async function bootstrap() {
    error.value = null;
    try {
      const status = await authApi.status();
      needsSetup.value = status.needs_setup;
      if (!status.needs_setup) {
        // 超时保护：/me 挂起时 ready 仍会在 ≤5s 内落定，不会永久首屏 loading。
        await _hydrateMe();
        if (meStatus.value === "error") {
          // 沿用原有语义：/me 失败视为未登录，落到登录页重试。
          user.value = null;
        }
      }
    } catch {
      // /status 失败（后端未起/超时）：保持未登录，落到登录页重试
      user.value = null;
      needsSetup.value = false;
    } finally {
      ready.value = true;
    }
  }

  async function login(username: string, password: string) {
    error.value = null;
    try {
      const summary = await authApi.login(username, password);
      user.value = { id: null, ...summary };
      // 守卫依据：登录成功即已就绪（否则守卫按旧 needsSetup 弹回登录页）
      needsSetup.value = false;
      ready.value = true;
      await _hydrateMe();
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
      throw e;
    }
  }

  async function setup(username: string, password: string, passwordConfirm: string) {
    error.value = null;
    try {
      const summary = await authApi.bootstrap(username, password, passwordConfirm);
      user.value = { id: null, ...summary };
      // 关键：建号成功后 must 刷新探活结论，否则守卫仍按 needsSetup=true 弹回 /setup
      needsSetup.value = false;
      ready.value = true;
      await _hydrateMe();
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
      throw e;
    }
  }

  async function logout() {
    // 先作废在途 /me：即使 abort 不生效（代理/浏览器排队），序号也会让迟到响应作废。
    _invalidateMe();
    user.value = null;
    meStatus.value = "idle";
    meError.value = null;
    try {
      await authApi.logout();
    } catch {
      // 接口失败也放行——本地态照清，服务端 cookie 自然过期
    } finally {
      // 等待接口期间可能又触发 /me（如守卫），收尾再清一次。
      _invalidateMe();
      user.value = null;
      meStatus.value = "idle";
      meError.value = null;
    }
  }

  return {
    user,
    needsSetup,
    ready,
    error,
    meStatus,
    meError,
    bootstrap,
    login,
    setup,
    logout,
    retryMe,
  };
});
