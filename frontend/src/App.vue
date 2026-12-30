<script setup lang="ts">
/** 应用外壳（P1 现代化改版）：左侧导航 + 顶栏（主题切换/用户/退出）。
 *  登录/首启页不套外壳。 */
import { computed } from "vue";
import { useRoute, useRouter } from "vue-router";
import { NButton, NConfigProvider, NMessageProvider, NSpace, NTag } from "naive-ui";
import AccountSwitcher from "./components/AccountSwitcher.vue";
import OrderStatusNotifier from "./components/OrderStatusNotifier.vue";
import TradeGuardBar from "./components/TradeGuardBar.vue";
import { APP_DATE_LOCALE, APP_LOCALE } from "./lib/naive_locale";
import { useAccountStore } from "./stores/account";
import { useAuthStore } from "./stores/auth";
import { useOwnerScopeStore } from "./stores/ownerScope";
import { useThemeStore } from "./stores/theme";
import { useTradeAccountsStore } from "./stores/tradeAccounts";
import { useTradingStore } from "./stores/trading";

const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const theme = useThemeStore();
const accountStore = useAccountStore();
const tradingStore = useTradingStore();
const tradeAccounts = useTradeAccountsStore();
const ownerScope = useOwnerScopeStore();

const isAuthPage = computed(() => route.name === "login" || route.name === "setup");

const NAV = computed(() => {
  const admin = auth.user?.role === "admin";
  return [
    { to: "/dashboard", label: "交易工作台", icon: "▤" },
    { to: "/market", label: "行情中心", icon: "◈" },
    { to: "/strategies", label: "策略库", icon: "⌘" },
    { to: "/rolls", label: "换月", icon: "⇄" },
    { to: "/backtest", label: "回测", icon: "▦" },
    { to: "/accounts", label: "交易账号", icon: "⚙" },
    ...(admin
      ? [
          { to: "/settings/costs", label: "成本配置", icon: "¥" },
          { to: "/settlements", label: "结算", icon: "▣" },
          { to: "/users", label: "用户", icon: "♙" },
        ]
      : []),
  ];
});

const TITLES: Record<string, string> = {
  dashboard: "交易工作台",
  market: "行情中心",
  symbol: "行情详情",
  strategies: "策略库",
  "strategy-new": "新建策略",
  "strategy-detail": "策略详情",
  rolls: "换月",
  backtest: "回测",
  "backtest-detail": "回测详情",
  settlements: "结算",
  costs: "成本配置",
  manual: "行情中心",
  accounts: "交易账号",
  users: "用户管理",
  password: "修改密码",
  "not-found": "页面不存在",
};

const pageTitle = computed(() => TITLES[String(route.name)] ?? "ATS 交易工作台");

async function logout() {
  // 退出登录必须停流并清空交易域 store，避免下一个会话看到上个账号数据。
  accountStore.stopStream();
  accountStore.reset();
  tradingStore.stopStream();
  tradingStore.reset();
  tradeAccounts.reset();
  ownerScope.reset();
  await auth.logout();
  void router.push("/login");
}
</script>

<template>
  <n-config-provider :theme="theme.naiveTheme()" :locale="APP_LOCALE" :date-locale="APP_DATE_LOCALE">
    <n-message-provider>
      <!-- 手工报单异步拒单回显（renderless）：必须在 NMessageProvider 内。 -->
      <OrderStatusNotifier />
      <div v-if="isAuthPage" class="auth-area">
        <router-view />
      </div>
      <div v-else class="shell">
        <aside class="sidebar">
          <div class="brand">
            <span class="brand-mark">ATS</span>
            <span class="brand-name">交易工作台</span>
          </div>
          <nav class="nav">
            <router-link v-for="item in NAV" :key="item.to" :to="item.to" class="nav-item" active-class="active">
              <span class="nav-icon">{{ item.icon }}</span>
              <span class="nav-label">{{ item.label }}</span>
            </router-link>
          </nav>
          <div class="sidebar-foot text-tertiary">AutoTradeSystem</div>
        </aside>
        <div class="main">
          <header class="topbar">
            <div class="topbar-left">
              <h1 class="page-title">{{ pageTitle }}</h1>
              <TradeGuardBar />
            </div>
            <n-space align="center" :size="12">
              <AccountSwitcher />
              <n-button v-if="ownerScope.viewingOther" size="tiny" type="warning" tertiary data-testid="owner-scope-readonly" @click="ownerScope.select(null)">
                只读查看 {{ ownerScope.ownerName ?? "他人账号" }} · 返回我的账号
              </n-button>
              <n-tag :bordered="false" size="small" :type="theme.mode === 'dark' ? 'info' : 'default'" style="cursor: pointer" @click="theme.toggle">
                {{ theme.mode === "dark" ? "暗色" : "亮色" }}
              </n-tag>
              <span class="username">{{ auth.user?.username ?? "" }}</span>
              <n-button size="tiny" quaternary @click="router.push('/password')">改密</n-button>
              <n-button size="tiny" tertiary @click="logout">退出</n-button>
            </n-space>
          </header>
          <main class="content">
            <!-- 只缓存行情列表/详情：两者往返时保留 DOM/listener/canvas，避免反复重建；
                 include 用组件 name（不是路由 name），其他页面不缓存（离开即卸载）。 -->
            <router-view v-slot="{ Component }">
              <keep-alive :max="2" :include="['MarketView', 'SymbolView']">
                <component :is="Component" />
              </keep-alive>
            </router-view>
          </main>
        </div>
      </div>
    </n-message-provider>
  </n-config-provider>
</template>

<style scoped>
.shell {
  display: flex;
  min-height: 100vh;
}
.sidebar {
  position: sticky;
  top: 0;
  height: 100vh;
  width: var(--sidebar-w);
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  background: var(--bg-surface);
  border-right: 1px solid var(--border);
  padding: 16px 10px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 4px 8px 16px;
}
.brand-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: var(--radius-md);
  background: var(--accent);
  color: #fff;
  font-weight: 700;
  font-size: 13px;
  letter-spacing: 0.5px;
}
.brand-name {
  font-size: 14px;
  font-weight: 600;
}
.nav {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.nav-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 10px;
  border-radius: var(--radius-md);
  color: var(--text-secondary);
  text-decoration: none;
  font-size: 13px;
  transition: var(--transition);
}
.nav-item:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.nav-item.active {
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 500;
}
.nav-icon {
  width: 18px;
  text-align: center;
}
.sidebar-foot {
  margin-top: auto;
  padding: 8px;
  font-size: 11px;
}
.main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.topbar {
  position: sticky;
  top: 0;
  z-index: 10;
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: var(--topbar-h);
  padding: 0 20px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border);
}
.topbar-left {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.page-title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
}
.username {
  font-size: 13px;
  color: var(--text-secondary);
}
.content {
  padding: var(--content-pad-y) var(--content-pad-x);
  max-width: var(--content-max-w);
  width: 100%;
  margin: 0 auto;
}
.auth-area {
  min-height: 100vh;
  background: var(--bg-page);
}
/* ≤1440：toast 下移到顶栏下方，避免遮挡右侧账号选择器（1280/1440 是常见验收宽度）。 */
@media (max-width: 1440px) {
  :global(.n-message-container.n-message-container--top) {
    top: calc(var(--topbar-h) + 12px) !important;
  }
}
/* U-15 ≤760：标题不换行；用户名在窄屏让位给账号切换与操作按钮（不折叠侧栏）。 */
@media (max-width: 760px) {
  .topbar {
    padding: 0 12px;
  }
  .topbar-left {
    gap: 8px;
  }
  .page-title {
    flex-shrink: 0;
    white-space: nowrap;
  }
  .username {
    display: none;
  }
  /* 窄屏 toast 宽度受视口约束，避免溢出。 */
  :global(.n-message) {
    max-width: calc(100vw - 24px) !important;
  }
}
</style>
