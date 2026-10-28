/** 交易账号共享状态：顶栏切换器与账号管理页共用一份，增删改后自动同步。 */
import { defineStore } from "pinia";
import { accountsApi, type TradeAccountView } from "../api/accounts";

export const useTradeAccountsStore = defineStore("tradeAccounts", {
  state: () => ({
    accounts: [] as TradeAccountView[],
    loaded: false,
  }),
  getters: {
    activeId: (s) => s.accounts.find((a) => a.is_active)?.id ?? null,
    /** 顶栏下拉选项（有账号才显示下拉，否则提示未登录交易账号） */
    options: (s) => s.accounts.map((a) => ({ label: `${a.name}（${a.user_id}）`, value: a.id })),
  },
  actions: {
    async load() {
      try {
        this.accounts = (await accountsApi.list()).accounts;
        this.loaded = true;
      } catch {
        // 顶栏非关键数据：失败静默，账号页仍可管理
      }
    },
  },
});
