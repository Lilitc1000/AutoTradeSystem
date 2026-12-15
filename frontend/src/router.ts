import { createRouter, createWebHistory } from "vue-router";
import { useAuthStore } from "./stores/auth";

const routes = [
  { path: "/", redirect: "/dashboard" },
  { path: "/login", name: "login", component: () => import("./views/LoginView.vue") },
  { path: "/setup", name: "setup", component: () => import("./views/SetupView.vue") },
  // R-26：/dashboard 就地升级为交易工作台（不新增 /trading、不做旧路由重定向）。
  {
    path: "/dashboard",
    name: "dashboard",
    component: () => import("./features/trading-desk").then((m) => m.TradingDeskView),
  },
  {
    path: "/market",
    name: "market",
    component: () => import("./features/market").then((m) => m.MarketView),
  },
  {
    path: "/market/:symbol",
    name: "symbol",
    component: () => import("./features/market").then((m) => m.SymbolView),
  },
  {
    path: "/strategies",
    name: "strategies",
    component: () => import("./features/strategy").then((m) => m.StrategiesView),
  },
  // 新建策略全页三步向导（必须放在 :strategyId 之前，避免被当成策略 id）。
  {
    path: "/strategies/new",
    name: "strategy-new",
    component: () => import("./features/strategy").then((m) => m.StrategyWizardView),
  },
  // S-08：列表/详情分离；详情承载历史版本、代码/参数编辑与 R-10 风控。
  {
    path: "/strategies/:strategyId",
    name: "strategy-detail",
    component: () => import("./features/strategy").then((m) => m.StrategyDetailView),
  },
  {
    path: "/backtest",
    name: "backtest",
    component: () => import("./features/backtest").then((m) => m.BacktestView),
  },
  // 回测列表/详情独立路由：同一组件由 :runId 驱动（避免复制加载/图表逻辑）。
  {
    path: "/backtest/:runId",
    name: "backtest-detail",
    component: () => import("./features/backtest").then((m) => m.BacktestView),
    props: true,
  },
  {
    path: "/settlements",
    name: "settlements",
    component: () => import("./features/settlement").then((m) => m.SettlementsView),
  },
  // /manual 已移除：下单统一在品种详情页（/market/:symbol）内嵌面板完成
  { path: "/manual", redirect: "/market" },
  {
    path: "/accounts",
    name: "accounts",
    component: () => import("./features/account").then((m) => m.AccountsView),
  },
  // 成本配置：仅管理员可用；普通用户直达会被守卫重定向到总览。
  {
    path: "/settings/costs",
    name: "costs",
    component: () => import("./features/cost").then((m) => m.CostProfilesView),
  },
  // 换月计划：列表/详情/人工介入；普通用户可见，后端按 owner 兜底。
  {
    path: "/rolls",
    name: "rolls",
    component: () => import("./features/roll").then((m) => m.RollsView),
  },
  {
    path: "/users",
    name: "users",
    component: () => import("./features/users").then((m) => m.UsersView),
  },
  { path: "/password", name: "password", component: () => import("./views/PasswordView.vue") },
  // S-12：未知路径在外壳内渲染 404，不留空白页（必须放在最后）。
  {
    path: "/:pathMatch(.*)*",
    name: "not-found",
    component: () => import("./views/NotFoundView.vue"),
  },
];

export const router = createRouter({
  history: createWebHistory(),
  routes,
});

/** 守卫目标解析（纯函数——单测直接覆盖，不走路由器）。
 *  返回 null = 放行；否则重定向到返回路径。 */
export function resolveGuardTarget(path: string, state: { ready: boolean; authenticated: boolean; needsSetup: boolean }): string | null {
  if (!state.ready) return null; // 引导探活中，先放行（首屏 loading）
  if (state.needsSetup) return path === "/setup" ? null : "/setup";
  if (!state.authenticated) return path === "/login" ? null : "/login";
  if (path === "/login" || path === "/setup") return "/dashboard";
  return null;
}

router.beforeEach(async (to) => {
  const auth = useAuthStore();
  if (!auth.ready) await auth.bootstrap();
  const target = resolveGuardTarget(to.path, {
    ready: auth.ready,
    authenticated: auth.user !== null,
    needsSetup: auth.needsSetup,
  });
  if (target) return target;
  // 用户管理与成本配置仅管理员可见；后端仍会做最终权限校验。
  if ((to.path === "/users" || to.path === "/settings/costs") && auth.user?.role !== "admin") {
    return "/dashboard";
  }
  return true;
});
