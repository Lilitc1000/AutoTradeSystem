/** 回测列表状态与加载（F5-B3，从 BacktestView 抽出）。
 *
 *  约束：轮询静默（不置 loading、不打断用户）；请求序号丢弃旧响应；
 *  普通用户强制 mine，admin 默认 mine（C16）。
 */

import { computed, ref, type Ref } from "vue";
import { backtestApi, type BacktestRunQuery, type BacktestRunSummary } from "../../../api/backtest";
import { usersApi, type UserView } from "../../../api/users";
import { errorText } from "../../../lib/errors";

export function useBacktestList(isAdmin: Ref<boolean>) {
  const runs = ref<BacktestRunSummary[]>([]);
  const loading = ref(false);
  const listError = ref<string | null>(null);
  const scope = ref<string>("mine");
  const adminUsers = ref<UserView[]>([]);
  const ownerId = ref<number | null>(null);
  let _listSeq = 0;

  const scopeOptions = [
    { label: "我的", value: "mine" },
    { label: "全部", value: "all" },
    { label: "指定用户", value: "owner" },
  ];

  const ownerOptions = computed(() =>
    adminUsers.value.map((item) => ({ label: item.username, value: item.id })),
  );

  function runsQuery(): BacktestRunQuery {
    if (isAdmin.value) {
      if (scope.value === "all") return { limit: 50, scope: "all" };
      if (scope.value === "owner" && ownerId.value !== null) {
        return { limit: 50, owner_id: ownerId.value };
      }
    }
    // 普通用户强制 mine；admin 默认 mine（C16）
    return { limit: 50, scope: "mine" };
  }

  async function refreshRuns(options: { silent?: boolean } = {}) {
    const seq = ++_listSeq;
    if (!options.silent) loading.value = true;
    try {
      const resp = await backtestApi.runs(runsQuery());
      if (seq !== _listSeq) return;
      runs.value = resp.runs;
      listError.value = null;
    } catch (e) {
      if (seq !== _listSeq) return;
      // 轮询失败且已有数据时不打断用户；首载/手动刷新失败要显式提示
      if (!options.silent || runs.value.length === 0) {
        listError.value = errorText(e);
      }
    } finally {
      if (seq === _listSeq && !options.silent) loading.value = false;
    }
  }

  async function loadAdminUsers() {
    if (!isAdmin.value || adminUsers.value.length > 0) return;
    try {
      adminUsers.value = (await usersApi.list()).users;
    } catch {
      adminUsers.value = [];
    }
  }

  async function onScopeChange(next: string | number | null) {
    const value = String(next ?? "mine");
    if (!["mine", "all", "owner"].includes(value)) return;
    scope.value = value;
    if (value === "owner") {
      await loadAdminUsers();
      if (ownerId.value === null) ownerId.value = adminUsers.value[0]?.id ?? null;
    }
    if (value !== "owner") ownerId.value = null;
    runs.value = [];
    await refreshRuns();
  }

  async function onOwnerChange(next: number | string | null) {
    ownerId.value = typeof next === "number" ? next : next === null ? null : Number(next) || null;
    runs.value = [];
    await refreshRuns();
  }

  return {
    runs,
    loading,
    listError,
    scope,
    adminUsers,
    ownerId,
    scopeOptions,
    ownerOptions,
    refreshRuns,
    loadAdminUsers,
    onScopeChange,
    onOwnerChange,
  };
}
