<script setup lang="ts">
/** 策略库列表（S-08/R-22/R-24）：策略名、品种/周期摘要、运行状态、更新时间、启停、详情。
 *
 *  列表/详情分离：本页只负责列表 + 新建策略，详情在 `StrategyDetailView.vue`
 *  （`/strategies/:strategyId`）。
 *  - 运行状态来自 C10 `instance_summary`（本地实例聚合兜底）；
 *  - admin 默认只看自己的策略，可切换“全部/指定用户”（C10 scope/owner_id）；
 *  - 列表启停调用 C15 批量端点；无实例时禁用并提示；
 *  - 新建策略改为全页三步向导 `/strategies/new`，本页只保留入口；
 *  - R-22 默认策略是后端 seed 的普通用户策略（`source_template_key`），列表标「默认」。
 */
import { computed, onMounted, onUnmounted, ref } from "vue";
import { useRouter } from "vue-router";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NPopconfirm,
  NSelect,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import {
  strategiesApi,
  type StrategyBrief,
  type StrategyInstance,
  type StrategyListOptions,
} from "../../api/strategies";
import { usersApi, type UserView } from "../../api/users";
import { useAuthStore } from "../../stores/auth";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import { errorText } from "../../lib/errors";
import { strategyTypeLabel } from "../../lib/status_text";
import {
  instancesOf,
  runStateLabel,
  runStateOf,
  strategySummaryText,
  type StrategyRunState,
} from "../../lib/strategy_display";

const router = useRouter();
const message = useMessage();
const auth = useAuthStore();
const tradeAccounts = useTradeAccountsStore();

const loading = ref(false);
const error = ref<string | null>(null);
const list = ref<StrategyBrief[]>([]);
const instances = ref<StrategyInstance[]>([]);
const busyStrategy = ref<string | null>(null);

const isAdmin = computed(() => auth.user?.role === "admin");
const hasActiveAccount = computed(() => tradeAccounts.activeId !== null);

/* ---------------- 数据加载 ---------------- */

const scope = ref<string>("mine");
const ownerId = ref<number | null>(null);
const adminUsers = ref<UserView[]>([]);

const listOptions = computed<StrategyListOptions | undefined>(() => {
  if (!isAdmin.value) return undefined;
  if (scope.value === "all") return { scope: "all" };
  if (scope.value === "owner" && ownerId.value !== null) {
    return { owner_id: ownerId.value };
  }
  // 默认 mine：不传 query，保持普通用户与既有调用同路径。
  return undefined;
});

const scopeOptions = [
  { label: "我的", value: "mine" },
  { label: "指定用户", value: "owner" },
  { label: "全部", value: "all" },
];

const ownerOptions = computed(() =>
  adminUsers.value.map((item) => ({ label: item.username, value: item.id })),
);

/** 与 BacktestView 对齐：用户名下拉，不手输数字 ID。 */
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
  } else {
    ownerId.value = null;
  }
  await refresh();
}

async function onOwnerChange(next: number | string | null) {
  ownerId.value = typeof next === "number" ? next : next === null ? null : Number(next) || null;
  await refresh();
}

async function refresh() {
  loading.value = true;
  error.value = null;
  try {
    const [nextList, nextInstances] = await Promise.all([
      strategiesApi.list(listOptions.value),
      strategiesApi.instances(),
    ]);
    list.value = nextList.strategies;
    instances.value = nextInstances.instances;
  } catch (e) {
    error.value = errorText(e);
  } finally {
    loading.value = false;
  }
}

/* ---------------- 行展示 ---------------- */

function itemInstances(item: StrategyBrief): StrategyInstance[] {
  return instancesOf(instances.value, item.id);
}

function itemSummary(item: StrategyBrief) {
  return runStateOf(item.instance_summary, itemInstances(item));
}

function itemSummaryText(item: StrategyBrief): string {
  return strategySummaryText(item.universe, itemInstances(item));
}

function runTagType(state: StrategyRunState): "success" | "warning" | "default" {
  if (state === "running") return "success";
  if (state === "mixed") return "warning";
  return "default";
}

function fmtTime(value: string | null | undefined): string {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function openDetail(item: StrategyBrief) {
  void router.push(`/strategies/${encodeURIComponent(item.strategy_id)}`);
}

/* ---------------- 批量启停 ---------------- */

/** 启动前核对版本可运行性（LEGACY 只读，不得启动）；结果按策略 id 缓存。 */
const runnableCache = ref<Record<string, boolean>>({});

async function _ensureRunnable(item: StrategyBrief): Promise<boolean | null> {
  if (item.runnable !== undefined) {
    runnableCache.value = { ...runnableCache.value, [item.strategy_id]: item.runnable };
    return item.runnable;
  }
  if (runnableCache.value[item.strategy_id] !== undefined) {
    return runnableCache.value[item.strategy_id];
  }
  try {
    const detail = await strategiesApi.get(item.strategy_id);
    const runnable = detail.runnable !== false && detail.kind !== "LEGACY";
    runnableCache.value = { ...runnableCache.value, [item.strategy_id]: runnable };
    return runnable;
  } catch (e) {
    error.value = errorText(e, "策略详情加载失败，暂不能启动");
    return null;
  }
}

async function toggleStrategy(item: StrategyBrief, action: "start" | "stop") {
  if (busyStrategy.value) return;
  if (action === "start" && !hasActiveAccount.value && !isAdmin.value) {
    message.warning("请先创建并激活交易账号");
    return;
  }
  busyStrategy.value = item.strategy_id;
  error.value = null;
  try {
    if (action === "start") {
      const runnable = await _ensureRunnable(item);
      if (runnable === null) return;
      if (!runnable) {
        message.warning("历史策略需迁移后运行，不能启动");
        return;
      }
    }
    const result =
      action === "start"
        ? await strategiesApi.startStrategy(item.strategy_id)
        : await strategiesApi.stopStrategy(item.strategy_id);
    const failed = result.failed ?? [];
    if (failed.length) {
      error.value = `部分实例操作失败：${failed
        .map((failure) => `${failure.instance_id}（${failure.message || failure.code}）`)
        .join("；")}`;
    } else {
      message.success(
        action === "start" ? "已提交启动该策略全部实例" : "已停止该策略全部实例，未自动平仓",
      );
    }
    await refresh();
  } catch (e) {
    error.value = errorText(e);
  } finally {
    busyStrategy.value = null;
  }
}

/* ---------------- 新建策略（全页向导） ---------------- */

function openCreate() {
  void router.push("/strategies/new");
}

/* ---------------- 生命周期 ---------------- */

onMounted(async () => {
  window.addEventListener("trade-account-changed", onAccountChanged);
  if (!tradeAccounts.loaded) await tradeAccounts.load();
  await refresh();
});

onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
});

function onAccountChanged() {
  void refresh();
  void tradeAccounts.load();
}
</script>

<template>
  <div class="strategies">
    <div class="page-head">
      <div>
        <div class="page-title">策略库</div>
        <div class="page-sub">策略列表 · 启停、查看详情、管理版本与保证金风控</div>
      </div>
      <n-space>
        <n-button size="small" :loading="loading" @click="refresh">刷新</n-button>
        <n-button size="small" type="primary" @click="openCreate">新建策略</n-button>
      </n-space>
    </div>

    <n-alert v-if="error" type="error" closable class="page-alert" @close="error = null">
      <div class="alert-row">
        <span>{{ error }}</span>
        <n-button size="tiny" tertiary data-testid="strategies-error-retry" @click="refresh">重试</n-button>
      </div>
    </n-alert>
    <n-alert type="info" :bordered="false" class="page-alert">
      策略在隔离运行环境中执行，无法访问数据库、交易凭证或网络，避免误操作与凭证泄露；启动时自动绑定当前激活交易账号，由账号环境决定仿真/实盘，绑定实盘账号还需管理员开通实盘权限。
    </n-alert>
    <n-alert
      v-if="tradeAccounts.loaded && !hasActiveAccount"
      type="warning"
      :bordered="false"
      class="page-alert"
      data-testid="strategies-no-active-account"
    >
      当前没有激活的交易账号：可以先创建实例，但启动前请先创建并激活交易账号。
    </n-alert>

    <n-card class="list-card">
      <div v-if="isAdmin" class="filters">
        <span class="filter-label">范围</span>
        <n-select
          :value="scope"
          :options="scopeOptions"
          size="small"
          class="scope-select"
          data-testid="strategies-scope"
          @update:value="onScopeChange"
        />
        <template v-if="scope === 'owner'">
          <n-select
            :value="ownerId"
            :options="ownerOptions"
            size="small"
            class="owner-select"
            placeholder="选择用户"
            data-testid="strategies-owner"
            @update:value="onOwnerChange"
          />
          <span v-if="ownerOptions.length === 0" class="filter-hint">暂无可选用户</span>
        </template>
      </div>

      <n-spin :show="loading">
        <n-empty v-if="list.length === 0 && !loading" description="还没有策略" class="empty-block" />
        <div class="strategy-table">
          <div class="strategy-head-row">
            <span>策略</span>
            <span>品种 / 周期</span>
            <span>运行状态</span>
            <span>更新时间</span>
            <span class="actions-head">操作</span>
          </div>
          <div
            v-for="item in list"
            :key="item.strategy_id"
            class="strategy-row strategy-item"
            data-testid="strategy-item"
            @click="openDetail(item)"
          >
            <div class="strategy-name-cell">
              <div class="strategy-name-line">
                <span class="strategy-name">{{ item.name || item.strategy_id }}</span>
                <n-tag
                  v-if="item.source_template_key"
                  size="tiny"
                  :bordered="false"
                  type="info"
                  data-testid="strategy-default-tag"
                >
                  默认
                </n-tag>
              </div>
              <div class="strategy-id num">{{ item.strategy_id }} · {{ strategyTypeLabel(item.type) }}</div>
            </div>
            <div class="strategy-summary num">{{ itemSummaryText(item) }}</div>
            <div class="strategy-state">
              <n-tag :bordered="false" :type="runTagType(itemSummary(item).status)">
                {{ runStateLabel(itemSummary(item).status) }}
              </n-tag>
              <span class="state-count num">{{ itemSummary(item).running }}/{{ itemSummary(item).total }}</span>
            </div>
            <div class="strategy-updated num">{{ fmtTime(item.updated_at ?? item.created_at) }}</div>
            <div class="strategy-actions" @click.stop>
              <template v-if="itemSummary(item).total === 0">
                <n-button size="tiny" disabled title="该策略没有实例">无实例</n-button>
              </template>
              <template v-else>
                <n-button
                  v-if="itemSummary(item).status !== 'running'"
                  size="tiny"
                  type="primary"
                  :loading="busyStrategy === item.strategy_id"
                  @click="toggleStrategy(item, 'start')"
                >
                  启动
                </n-button>
                <n-popconfirm
                  v-if="itemSummary(item).status !== 'stopped'"
                  positive-text="停止全部实例"
                  negative-text="取消"
                  @positive-click="toggleStrategy(item, 'stop')"
                >
                  <template #trigger>
                    <n-button
                      size="tiny"
                      type="error"
                      tertiary
                      :loading="busyStrategy === item.strategy_id"
                    >
                      停止
                    </n-button>
                  </template>
                  停止只结束策略运行，不会自动平仓；已有持仓请自行确认保护单或手工处理。
                </n-popconfirm>
              </template>
              <n-button size="tiny" @click="openDetail(item)">详情</n-button>
            </div>
          </div>
        </div>
      </n-spin>
    </n-card>

  </div>
</template>

<style scoped>
.strategies {
  padding: 4px 0 24px;
}
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  margin-bottom: 12px;
}
.page-title {
  font-weight: 600;
  font-size: var(--page-title-size);
}
.page-sub {
  color: var(--text-tertiary);
  font-size: 12px;
  margin-top: 4px;
}
.page-alert {
  margin-bottom: var(--page-gap);
}
.alert-row {
  gap: 12px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.list-card {
  min-height: 420px;
}
.filters {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: var(--page-gap);
}
.filter-label {
  font-size: 12px;
  color: var(--text-tertiary);
}
.scope-select {
  width: 130px;
}
.owner-select {
  width: 150px;
}
.filter-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.strategy-table {
  display: flex;
  flex-direction: column;
}
.strategy-head-row,
.strategy-row {
  display: grid;
  grid-template-columns: minmax(180px, 1.4fr) minmax(140px, 1fr) 120px 130px minmax(180px, auto);
  align-items: center;
  gap: 12px;
}
.strategy-head-row {
  padding: 6px 10px;
  font-size: 11px;
  color: var(--text-tertiary);
  border-bottom: 1px solid var(--border);
}
.strategy-row {
  padding: 10px;
  border-bottom: 1px solid var(--border);
  border-radius: 8px;
  cursor: pointer;
}
.strategy-row:hover {
  background: var(--bg-hover);
}
.strategy-name-line {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.strategy-name {
  font-size: 13px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.strategy-id {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.strategy-summary {
  font-size: 12px;
  color: var(--text-secondary);
}
.strategy-state {
  display: flex;
  align-items: center;
  gap: 6px;
}
.state-count {
  font-size: 11px;
  color: var(--text-tertiary);
}
.strategy-updated {
  font-size: 12px;
  color: var(--text-tertiary);
}
.strategy-actions {
  display: flex;
  gap: 6px;
  justify-content: flex-end;
  flex-wrap: wrap;
}
.actions-head {
  text-align: right;
}
.empty-block {
  display: flex;
  align-items: center;
  justify-content: center;
  /* U-15：列表空态最小高度取 360–400 档，低于 360 会显得塌陷。 */
  min-height: 380px;
  padding: 24px 0;
}
@media (max-width: 760px) {
  .page-head { align-items: flex-start; flex-direction: column; gap: 8px; }
}
@media (max-width: 900px) {
  .strategy-head-row {
    display: none;
  }
  .strategy-row {
    grid-template-columns: 1fr;
    gap: 6px;
  }
  .strategy-actions {
    justify-content: flex-start;
  }
}
</style>
