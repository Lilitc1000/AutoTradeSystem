/** 工作台账号上下文（R-26）：资金摘要 + scope + SSE 刷新信号。
 *
 *  迁移自 HomeView 的账号/三态/SSE 语义：
 *  - 无 active 账号（且非 owner 只读视图）不发交易类请求，页面进入空态；
 *  - owner 切换（admin 查看他人）只读，数据按 owner_id 聚合；
 *  - SSE 成交/订单事件到达 → account store 静默刷新 → `refreshToken` 递增，
 *    各 Tab 据此静默刷新当前页（不重置 page/limit/筛选）。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import type { StreamError } from "../../../api/stream";
import { useAccountStore } from "../../../stores/account";
import { useActiveRollsStore } from "../../../stores/activeRolls";
import { useOwnerScopeStore } from "../../../stores/ownerScope";
import { useTradeAccountsStore } from "../../../stores/tradeAccounts";
import { useTradingStore } from "../../../stores/trading";

export function useDeskAccount() {
  const account = useAccountStore();
  const tradeAccounts = useTradeAccountsStore();
  const ownerScope = useOwnerScopeStore();
  const trading = useTradingStore();
  const rolls = useActiveRollsStore();
  const router = useRouter();

  /** 查看他人 owner：只读；数据按 owner_id 聚合，不绑定本地 active。 */
  const readOnly = computed(() => ownerScope.viewingOther);
  const hasAccount = computed(() => readOnly.value || tradeAccounts.activeId !== null);
  /** 请求作用域：owner 视图用 owner_id，本人用 activeId。 */
  const accountId = computed<number | null>(() =>
    readOnly.value ? null : tradeAccounts.activeId,
  );
  const ownerId = computed<number | null>(() => (readOnly.value ? ownerScope.ownerId : null));
  const scopeKey = computed(() =>
    ownerId.value !== null
      ? `owner:${ownerId.value}`
      : accountId.value !== null
        ? `account:${accountId.value}`
        : "none",
  );

  const tradeAccount = computed(() => (readOnly.value ? null : tradeAccounts.active));
  const accountsLoading = computed(() => !tradeAccounts.loaded && !tradeAccounts.error);
  const noActiveAccount = computed(
    () => !readOnly.value && tradeAccounts.loaded && tradeAccounts.activeId === null,
  );
  const accountsError = computed(() => tradeAccounts.error);
  const accountError = computed(() => account.error);
  const dataFailed = computed(() => account.status === "error");
  const firstLoad = computed(
    () => account.lastUpdatedAt === null && (account.status === "idle" || account.status === "loading"),
  );

  /** 合并 account/trading 两条 SSE 的连接错误：401 优先，其次终止性错误。 */
  const streamIssue = computed<StreamError | null>(() => {
    const issues = [account.streamError, trading.streamError].filter(
      (item): item is StreamError => item !== null,
    );
    if (issues.length === 0) return null;
    return (
      issues.find((item) => item.status === 401) ??
      issues.find((item) => !item.retryable) ??
      issues[0]
    );
  });
  const streamActionText = computed(() =>
    streamIssue.value?.status === 401 ? "重新登录" : "立即重试",
  );

  /** SSE/轮询刷新后递增；Tab 监听它静默刷新当前页。 */
  const refreshToken = ref(0);
  watch(
    () => account.lastUpdatedAt,
    (value) => {
      if (value !== null) refreshToken.value += 1;
    },
  );

  function handleStreamAction(): void {
    if (streamIssue.value?.status === 401) {
      account.stopStream();
      trading.stopStream();
      void router.push("/login");
      return;
    }
    account.retryStream();
    trading.retryStream();
  }

  async function refreshData(): Promise<void> {
    await account.refresh();
    void rolls.refresh();
  }

  async function retry(): Promise<void> {
    await tradeAccounts.load();
    await refreshData();
  }

  function onScopeChanged(): void {
    // owner 切换：清空 refreshToken 语义由各 Tab 的 scopeKey bind 处理；
    // 这里只确保资金摘要/换月标记跟随新 scope 刷新。
    void refreshData();
  }

  watch(() => ownerScope.ownerId, onScopeChanged);

  onMounted(async () => {
    await tradeAccounts.load();
    rolls.ensure();
    await account.refresh();
    account.startStream();
    trading.startStream();
    window.addEventListener("trade-account-changed", onScopeChanged);
  });

  onUnmounted(() => {
    account.stopStream();
    trading.stopStream();
    window.removeEventListener("trade-account-changed", onScopeChanged);
  });

  return {
    account,
    tradeAccounts,
    ownerScope,
    rolls,
    readOnly,
    hasAccount,
    accountId,
    ownerId,
    scopeKey,
    tradeAccount,
    accountsLoading,
    noActiveAccount,
    accountsError,
    accountError,
    dataFailed,
    firstLoad,
    streamIssue,
    streamActionText,
    refreshToken,
    handleStreamAction,
    refreshData,
    retry,
  };
}
