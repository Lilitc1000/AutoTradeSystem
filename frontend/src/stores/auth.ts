/** 鉴权 store：会话状态 + 引导探活 / 登录 / 首启建号 / 登出。
 *  cookie 由服务端管理——这里只存用户信息与探活结果。 */

import { defineStore } from "pinia";
import { ref } from "vue";
import { authApi, type AuthUser } from "../api/auth";

export const useAuthStore = defineStore("auth", () => {
  const user = ref<AuthUser | null>(null);
  const needsSetup = ref(false);
  const ready = ref(false);
  const error = ref<string | null>(null);

  async function bootstrap() {
    error.value = null;
    try {
      const status = await authApi.status();
      needsSetup.value = status.needs_setup;
      if (!status.needs_setup) {
        user.value = await authApi.me();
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
      user.value = await authApi.login(username, password);
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
      throw e;
    }
  }

  async function setup(username: string, password: string, passwordConfirm: string) {
    error.value = null;
    try {
      user.value = await authApi.bootstrap(username, password, passwordConfirm);
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
      throw e;
    }
  }

  async function logout() {
    try {
      await authApi.logout();
    } catch {
      // 接口失败也放行——本地态照清，服务端 cookie 自然过期
    } finally {
      user.value = null;
    }
  }

  return { user, needsSetup, ready, error, bootstrap, login, setup, logout };
});
