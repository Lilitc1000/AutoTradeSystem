<script setup lang="ts">
/** 应用外壳：顶部导航（P0 起带登录态——用户名 + 退出）。
 *  登录/首启页不套外壳（isAuthPage 分支单独渲染）。 */
import { computed } from "vue";
import { useRoute, useRouter } from "vue-router";
import { NButton, NConfigProvider, NMessageProvider } from "naive-ui";
import { useAuthStore } from "./stores/auth";

const route = useRoute();
const router = useRouter();
const auth = useAuthStore();

const isAuthPage = computed(() => route.name === "login" || route.name === "setup");

async function logout() {
  await auth.logout();
  void router.push("/login");
}
</script>

<template>
  <n-config-provider>
    <n-message-provider>
      <div v-if="isAuthPage" class="auth-area">
        <router-view />
      </div>
      <div v-else class="shell">
        <header class="topbar">
          <span class="brand">ATS 交易工作台</span>
          <nav>
            <router-link to="/dashboard">总览</router-link>
            <router-link to="/trading">交易监控</router-link>
            <router-link to="/accounts">交易账号</router-link>
            <router-link to="/manual">手动下单</router-link>
          </nav>
          <n-space class="user-area" align="center">
            <span class="dim">{{ auth.user?.username ?? "" }}</span>
            <n-button size="small" @click="logout">退出</n-button>
          </n-space>
        </header>
        <main class="content">
          <router-view />
        </main>
      </div>
    </n-message-provider>
  </n-config-provider>
</template>

<style>
.shell {
  min-height: 100vh;
  background: var(--color-bg, #f5f5f5);
}
.topbar {
  display: flex;
  align-items: center;
  gap: 24px;
  padding: 10px 20px;
  background: #fff;
  border-bottom: 1px solid #e5e5e5;
}
.brand {
  font-weight: 600;
}
.topbar nav a {
  margin-right: 16px;
  color: #333;
  text-decoration: none;
}
.topbar nav a.router-link-active {
  color: #18a058;
  font-weight: 600;
}
.user-area {
  margin-left: auto;
}
.content {
  padding: 20px;
  max-width: 1200px;
  margin: 0 auto;
}
.dim {
  color: #888;
  font-size: 12px;
}
</style>
