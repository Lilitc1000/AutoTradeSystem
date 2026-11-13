/** 统一 owner 作用域（P2-01）：admin 显式查看他人账号时的只读数据范围。
 *
 *  核心约束：
 *  - `ownerId === null` 表示“本人”，与交易 active 账号完全解耦；切换 owner 不调用
 *    activate，不改变顶栏 AccountSwitcher / 下单账号。
 *  - `viewingOther=true` 时所有数据页面按 `owner_id` 聚合查询，并禁止下单/撤单/改单/
 *    保护单写操作（后端仍会兜底校验权限）。
 *  - 普通用户没有筛选能力；`select()` 对非 admin 直接忽略，ownerId 恒为 null。
 *  - 账号页与数据页共享同一份作用域：账号页筛选后 Home/结算/保护单自动跟随。
 */
import { computed, ref } from "vue";
import { defineStore } from "pinia";
import { accountsApi, type TradeAccountView } from "../api/accounts";
import { usersApi, type UserView } from "../api/users";
import { useAuthStore } from "./auth";

export const useOwnerScopeStore = defineStore("ownerScope", () => {
  /** null = 本人；非 null = 显式查看该 owner（仅 admin）。 */
  const ownerId = ref<number | null>(null);
  const ownerName = ref<string | null>(null);
  /** admin owner 下拉候选。 */
  const users = ref<UserView[]>([]);
  /** 当前查看 owner 的账号（用于结算权益曲线等必须落到单账号的接口）。 */
  const ownerAccounts = ref<TradeAccountView[]>([]);
  const loadingAccounts = ref(false);
  const error = ref<string | null>(null);

  const auth = useAuthStore();
  const myId = computed(() => auth.user?.id ?? null);
  const isAdmin = computed(() => auth.user?.role === "admin");
  /** 是否正在查看他人：只读，不得下单/撤单/改单/保护单写。 */
  const viewingOther = computed(() => ownerId.value !== null);
  /** 只读标记：语义同 viewingOther，供页面显式判断（避免误用 activeId）。 */
  const readOnly = computed(() => viewingOther.value);
  /** 他人 owner 的落点账号：优先 active，否则首个；无账号为 null（结算曲线等用）。 */
  const scopedAccountId = computed<number | null>(() => {
    const rows = ownerAccounts.value;
    return rows.find((row) => row.is_active)?.id ?? rows[0]?.id ?? null;
  });

  /** 下拉值：本人用 myId 表示（与 ownerId=null 等价），普通用户不渲染。 */
  const options = computed(() => {
    const list: Array<{ label: string; value: number }> = [];
    for (const user of users.value) {
      list.push({
        label: user.id === myId.value ? `我的账号（${user.username}）` : user.username,
        value: user.id,
      });
    }
    if (myId.value !== null && !list.some((item) => item.value === myId.value)) {
      list.unshift({ label: "我的账号", value: myId.value });
    }
    return list;
  });

  async function loadUsers(): Promise<void> {
    if (!isAdmin.value) return;
    try {
      users.value = (await usersApi.list()).users ?? [];
    } catch {
      // 仅筛选标签降级；不覆盖业务数据错误。
      users.value = [];
    }
  }

  async function loadOwnerAccounts(): Promise<void> {
    if (ownerId.value === null) {
      ownerAccounts.value = [];
      return;
    }
    const target = ownerId.value;
    loadingAccounts.value = true;
    error.value = null;
    try {
      const resp = await accountsApi.list({ ownerId: target });
      // 快速切换时丢弃旧 owner 的响应。
      if (ownerId.value !== target) return;
      ownerAccounts.value = resp.accounts;
      ownerName.value = resp.owner_name ?? ownerName.value;
    } catch (e) {
      if (ownerId.value !== target) return;
      ownerAccounts.value = [];
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      if (ownerId.value === target) loadingAccounts.value = false;
    }
  }

  /** 选择作用域：传入下拉的 user id；本人 id 归一化为 null。 */
  async function select(userId: number | null): Promise<void> {
    if (!isAdmin.value) {
      ownerId.value = null;
      ownerName.value = null;
      ownerAccounts.value = [];
      return;
    }
    const next = userId === null || userId === myId.value ? null : userId;
    ownerId.value = next;
    ownerAccounts.value = [];
    ownerName.value =
      next === null ? null : (users.value.find((user) => user.id === next)?.username ?? null);
    if (next !== null) await loadOwnerAccounts();
  }

  /** 回到“我的账号”；退出登录/切换会话时也必须清空。 */
  function reset(): void {
    ownerId.value = null;
    ownerName.value = null;
    ownerAccounts.value = [];
    users.value = [];
    loadingAccounts.value = false;
    error.value = null;
  }

  return {
    ownerId,
    ownerName,
    users,
    ownerAccounts,
    loadingAccounts,
    error,
    myId,
    isAdmin,
    viewingOther,
    readOnly,
    scopedAccountId,
    options,
    loadUsers,
    loadOwnerAccounts,
    select,
    reset,
  };
});
