/** 换月活动计划共享视图（设计 §14.4）：保护单/策略详情/总览持仓的联动标记数据源。
 *
 *  边界：
 *  - 只读：仅调用 `GET /api/rolls`，不做任何写操作；查看他人 owner 时按 owner 只读查询。
 *  - 错误静默：标记是辅助信息，拉取失败不抛出、不阻塞页面，也不清掉同作用域上次成功数据；
 *    调用方无需渲染错误/重试。
 *  - 账号切换：`ensure()` 注册一次 watch（active 账号 / owner 作用域），变化即重拉；
 *    旧响应靠请求序号丢弃。
 *  - 本人视图不传 account_id：后端默认返回本人 active+retained 账号的计划，这样策略实例
 *    绑定 retained 账号时仍能匹配；所有映射都带 account_id 键，绝不跨账号匹配。
 *  - “已迁移”只认 COMPLETED 计划 + 新合约；旧合约仍有仓时不算已迁移，避免误导。
 */
import { computed, ref, watch } from "vue";
import { defineStore } from "pinia";
import { rollsApi, type RollPlanView } from "../api/rolls";
import { useTradeAccountsStore } from "./tradeAccounts";
import { useOwnerScopeStore } from "./ownerScope";
import {
  ROLL_MARK_LABELS,
  isActiveRollStatus,
  isRunningRollStatus,
  rollMarkKind,
  type RollMarkKind,
} from "../lib/roll_marks";

export interface RollMark {
  kind: RollMarkKind;
  label: string;
  planId: string | null;
}

/** 计划列表未分页：completed 只保留最近 N 条用于“已迁移”映射，防止历史无限增长。 */
const MAX_COMPLETED_PLANS = 200;

function _planTime(plan: RollPlanView): number {
  const raw = plan.detected_at ?? plan.event_ts ?? plan.finished_at ?? "";
  const ts = new Date(raw).getTime();
  return Number.isNaN(ts) ? 0 : ts;
}

function _newest(plans: RollPlanView[]): RollPlanView | null {
  let best: RollPlanView | null = null;
  for (const plan of plans) {
    if (best === null || _planTime(plan) > _planTime(best)) best = plan;
  }
  return best;
}

export const useActiveRollsStore = defineStore("activeRolls", () => {
  const plans = ref<RollPlanView[]>([]);
  const loaded = ref(false);
  const refreshing = ref(false);
  const error = ref<string | null>(null);

  /** 数据作用域（owner:ID / self）；切换时必须清空，禁止旧账号标记短暂串台。 */
  let _dataKey: string | null = null;
  let _seq = 0;
  let _inflightKey: string | null = null;
  let _watching = false;

  const activePlans = computed(() => plans.value.filter((plan) => isActiveRollStatus(plan.status)));

  const _planById = computed(() => {
    const map = new Map<string, RollPlanView>();
    for (const plan of plans.value) map.set(plan.plan_id, plan);
    return map;
  });

  /** 旧合约 → active plan；同合约多计划时优先执行中，其次最新。 */
  const _oldContractMap = computed(() => {
    const map = new Map<string, RollPlanView>();
    for (const plan of activePlans.value) {
      const key = `${plan.account_id}:${plan.old_contract}`;
      const current = map.get(key);
      if (
        current === undefined ||
        (isRunningRollStatus(plan.status) && !isRunningRollStatus(current.status)) ||
        (isRunningRollStatus(plan.status) === isRunningRollStatus(current.status) &&
          _planTime(plan) > _planTime(current))
      ) {
        map.set(key, plan);
      }
    }
    return map;
  });

  /** 新合约 → 最近 COMPLETED plan（“已迁移”标记）。 */
  const _completedNewMap = computed(() => {
    const map = new Map<string, RollPlanView>();
    for (const plan of plans.value) {
      if (plan.status !== "COMPLETED") continue;
      const key = `${plan.account_id}:${plan.new_contract}`;
      const current = map.get(key);
      if (current === undefined || _planTime(plan) > _planTime(current)) map.set(key, plan);
    }
    return map;
  });

  const _activeBySymbol = computed(() => {
    const map = new Map<string, RollPlanView[]>();
    for (const plan of activePlans.value) {
      const key = `${plan.account_id}:${plan.symbol}`;
      const list = map.get(key);
      if (list) list.push(plan);
      else map.set(key, [plan]);
    }
    return map;
  });

  function planById(planId: string | null | undefined): RollPlanView | null {
    if (!planId) return null;
    return _planById.value.get(planId) ?? null;
  }

  function planForOldContract(accountId: number | null, contract: string): RollPlanView | null {
    if (accountId === null || !contract) return null;
    return _oldContractMap.value.get(`${accountId}:${contract}`) ?? null;
  }

  function completedForNewContract(accountId: number | null, contract: string): RollPlanView | null {
    if (accountId === null || !contract) return null;
    return _completedNewMap.value.get(`${accountId}:${contract}`) ?? null;
  }

  /** 持仓/合约标记：旧合约 active → 待移仓/移仓中；新合约已完成 → 已迁移。 */
  function markForContract(accountId: number | null, contract: string): RollMark | null {
    const active = planForOldContract(accountId, contract);
    if (active) {
      const kind = rollMarkKind(active.status);
      return { kind, label: ROLL_MARK_LABELS[kind], planId: active.plan_id };
    }
    const completed = completedForNewContract(accountId, contract);
    if (completed) {
      return {
        kind: "MIGRATED",
        label: `已迁移至 ${completed.new_contract}`,
        planId: completed.plan_id,
      };
    }
    return null;
  }

  /** 策略实例：账号 + 任一订阅品种命中 active plan。 */
  function planForInstance(accountId: number | null, symbols: string[]): RollPlanView | null {
    if (accountId === null || symbols.length === 0) return null;
    const matched: RollPlanView[] = [];
    for (const symbol of symbols) {
      matched.push(...(_activeBySymbol.value.get(`${accountId}:${symbol}`) ?? []));
    }
    return _newest(matched);
  }

  /** retained 判定只信后端运行态字段；判定不可用/字段缺失时返回 false（不臆断）。 */
  function isRetainedAccount(accountId: number | null): boolean {
    if (accountId === null) return false;
    const ownerScope = useOwnerScopeStore();
    const rows = ownerScope.viewingOther
      ? ownerScope.ownerAccounts
      : useTradeAccountsStore().accounts;
    const row = rows.find((item) => item.id === accountId);
    if (!row || row.runtime_state_available === false) return false;
    return row.runtime_state === "RETAINED";
  }

  async function refresh(): Promise<void> {
    const tradeAccounts = useTradeAccountsStore();
    const ownerScope = useOwnerScopeStore();
    const viewingOther = ownerScope.viewingOther;
    if (viewingOther && ownerScope.ownerId === null) return;
    // 本人无激活账号时不发请求（不把“全部账号”当成交易上下文）。
    if (!viewingOther && tradeAccounts.loaded && tradeAccounts.activeId === null) {
      _seq += 1;
      _dataKey = "self";
      plans.value = [];
      loaded.value = true;
      error.value = null;
      refreshing.value = false;
      return;
    }
    if (!viewingOther && !tradeAccounts.loaded) return;

    const key = viewingOther ? `owner:${ownerScope.ownerId}` : "self";
    if (_dataKey !== key) {
      plans.value = [];
      loaded.value = false;
    }
    _dataKey = key;
    // 同作用域在途请求去重：页面手动刷新与账号 watch 不同时打两枪。
    if (_inflightKey === key) return;
    _inflightKey = key;
    const seq = ++_seq;
    refreshing.value = true;
    error.value = null;
    try {
      const resp = await rollsApi.list(
        viewingOther ? { owner_id: ownerScope.ownerId } : undefined,
      );
      if (seq !== _seq || _dataKey !== key) return;
      const active = resp.rolls.filter((plan) => isActiveRollStatus(plan.status));
      const completed = resp.rolls
        .filter((plan) => plan.status === "COMPLETED")
        .sort((a, b) => _planTime(b) - _planTime(a))
        .slice(0, MAX_COMPLETED_PLANS);
      // 终态其它计划（取消/人工）不参与映射，直接丢弃。
      plans.value = [...active, ...completed];
      loaded.value = true;
    } catch (e) {
      if (seq !== _seq || _dataKey !== key) return;
      // 静默：保留同作用域上次成功数据，标记最多轻微滞后，不阻塞页面。
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      if (_inflightKey === key) _inflightKey = null;
      if (seq === _seq) refreshing.value = false;
    }
  }

  /** 页面挂载时调用一次：注册账号切换重拉并立即拉取（幂等）。 */
  function ensure(): void {
    if (!_watching) {
      _watching = true;
      watch(
        () => [useTradeAccountsStore().activeId, useOwnerScopeStore().ownerId] as const,
        () => {
          void refresh();
        },
      );
    }
    void refresh();
  }

  return {
    plans,
    activePlans,
    loaded,
    refreshing,
    error,
    planById,
    planForOldContract,
    completedForNewContract,
    markForContract,
    planForInstance,
    isRetainedAccount,
    refresh,
    ensure,
  };
});
