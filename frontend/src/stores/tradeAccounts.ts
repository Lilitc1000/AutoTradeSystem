/** 交易账号共享状态：顶栏切换器与账号管理页共用一份，增删改后自动同步。
 *
 *  W12-A/S-11：交易上下文（activeId/active/切换器选项）只认 `owner_id === /me.id`
 *  的账号。admin 列表可含他人账号（账号管理页显式查看），但他人 active 不得成为
 *  当前交易上下文/SSE/下单依据；admin 自己没有 active 时 activeId 必须为 null。
 *  /me.id 缺失（归属未知）时同样 fail-closed：不猜测他人账号。
 */
import { defineStore } from "pinia";
import { accountsApi, type TradeAccountView } from "../api/accounts";
import { useAuthStore } from "./auth";

/** 当前登录用户 id；/me 未取到或失败时为 null（交易上下文不可用）。 */
function _myId(): number | null {
  return useAuthStore().user?.id ?? null;
}

export const useTradeAccountsStore = defineStore("tradeAccounts", {
  state: () => ({
    accounts: [] as TradeAccountView[],
    loaded: false,
    error: null as string | null,
  }),
  getters: {
    /** 当前用户 id（供页面判断“归属未知”）。 */
    myId: (): number | null => _myId(),
    /** 只取本人账号的 active；无本人 active（含 admin 无自己的）→ null。 */
    active: (s): TradeAccountView | null => {
      const myId = _myId();
      if (myId === null) return null;
      return s.accounts.find((a) => a.is_active && a.owner_id === myId) ?? null;
    },
    activeId(): number | null {
      return this.active?.id ?? null;
    },
    /** 顶栏下拉选项：默认 mine，只显示 name（不暴露资金账号/user_id）。
     *  归属未知时为空，避免把他人账号选成当前交易上下文。 */
    options: (s): Array<{ label: string; value: number }> => {
      const myId = _myId();
      if (myId === null) return [];
      return s.accounts
        .filter((a) => a.owner_id === myId)
        .map((a) => ({ label: a.name, value: a.id }));
    },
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
