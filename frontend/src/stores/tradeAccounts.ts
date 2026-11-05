/** 交易账号共享状态：顶栏切换器与账号管理页共用一份，增删改后自动同步。 */
import { defineStore } from "pinia";
import { accountsApi, type TradeAccountView } from "../api/accounts";

export const useTradeAccountsStore = defineStore("tradeAccounts", {
  state: () => ({
    accounts: [] as TradeAccountView[],
    loaded: false,
    error: null as string | null,
  }),
  getters: {
    activeId: (s) => s.accounts.find((a) => a.is_active)?.id ?? null,
    active: (s) => s.accounts.find((a) => a.is_active) ?? null,
    /** 顶栏下拉选项（有账号才显示下拉，否则提示未登录交易账号） */
    options: (s) => s.accounts.map((a) => ({ label: `${a.name}（${a.user_id}）`, value: a.id })),
  },
  actions: {
    async load() {
      try {
        this.accounts = (await accountsApi.list()).accounts;
        this.loaded = true;
        this.error = null;
      } catch (e) {
        // 顶栏非关键数据：不抛错，但把错误暴露给页面渲染 + 重试。
        this.accounts = [];
        this.loaded = false;
        this.error = e instanceof Error ? e.message : String(e);
      }
    },
    /** 退出登录/切换失败时清空，避免旧账号列表在新会话中闪现。 */
    reset() {
      this.accounts = [];
      this.loaded = false;
      this.error = null;
    },
  },
});
