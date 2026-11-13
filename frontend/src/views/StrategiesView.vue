<script setup lang="ts">
/** 策略库列表（S-08）：策略名、品种/周期摘要、运行状态、更新时间、启停、详情。
 *
 *  列表/详情分离：本页只负责列表 + 新建策略，详情在 `StrategyDetailView.vue`
 *  （`/strategies/:strategyId`）。
 *  - 运行状态来自 C10 `instance_summary`（本地实例聚合兜底）；
 *  - admin 默认只看自己的策略，可切换“全部/指定用户”（C10 scope/owner_id）；
 *  - 列表启停调用 C15 批量端点；无实例时禁用并提示。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import { useRouter } from "vue-router";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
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
} from "../api/strategies";
import { usersApi, type UserView } from "../api/users";
import { useAuthStore } from "../stores/auth";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { errorText } from "../lib/errors";
import { strategyTypeLabel } from "../lib/status_text";
import {
  instancesOf,
  runStateLabel,
  runStateOf,
  strategySummaryText,
  type StrategyRunState,
} from "../lib/strategy_display";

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
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}:${pad(date.getSeconds())}`;
}

function openDetail(item: StrategyBrief) {
  void router.push(`/strategies/${encodeURIComponent(item.strategy_id)}`);
}

/* ---------------- 批量启停 ---------------- */

async function toggleStrategy(item: StrategyBrief, action: "start" | "stop") {
  if (busyStrategy.value) return;
  if (action === "start" && !hasActiveAccount.value && !isAdmin.value) {
    message.warning("请先创建并激活交易账号");
    return;
  }
  busyStrategy.value = item.strategy_id;
  error.value = null;
  try {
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
        action === "start" ? "已提交启动该策略全部实例" : "已停止该策略全部实例",
      );
    }
    await refresh();
  } catch (e) {
    error.value = errorText(e);
  } finally {
    busyStrategy.value = null;
  }
}

/* ---------------- 新建策略 ---------------- */

const DEFAULT_CODE = [
  "from futures_trading.strategy_sdk import Strategy, Context, Bar",
  "",
  "class MyStrategy(Strategy):",
  '    name = "my-strategy"',
  '    supported_intervals = ("15m",)',
  '    params_schema = {"fast": {"type": "int", "default": 10}}',
  "",
  "    def on_bar(self, ctx: Context, bar: Bar) -> None:",
  '        if ctx.position("rb") is None:',
  '            ctx.buy("rb", reason="demo")',
].join("\n");

const createOpen = ref(false);
const createBusy = ref(false);
const createError = ref<string | null>(null);
const createForm = reactive({
  name: "",
  universe: "rb",
  schema: "{}",
  params: "{}",
  code: DEFAULT_CODE,
});

function openCreate() {
  createForm.name = "";
  createForm.universe = "rb";
  createForm.schema = "{}";
  createForm.params = "{}";
  createForm.code = DEFAULT_CODE;
  createError.value = null;
  createOpen.value = true;
}

function parseJson(text: string, label: string): Record<string, unknown> {
  if (!text.trim()) return {};
  try {
    const value = JSON.parse(text) as unknown;
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      throw new Error(`${label}必须是 JSON 对象`);
    }
    return value as Record<string, unknown>;
  } catch (e) {
    throw new Error(`${label}解析失败：${e instanceof Error ? e.message : String(e)}`);
  }
}

async function submitCreate() {
  if (createBusy.value) return;
  createError.value = null;
  try {
    if (!createForm.name.trim()) throw new Error("请填写策略名称");
    if (!createForm.code.trim()) throw new Error("策略代码不能为空");
    const universe = createForm.universe
      .split(/[,，\s]+/)
      .map((item) => item.trim())
      .filter(Boolean);
    createBusy.value = true;
    const created = await strategiesApi.create({
      name: createForm.name.trim(),
      code: createForm.code,
      params_schema: parseJson(createForm.schema, "参数 schema"),
      universe,
      params: parseJson(createForm.params, "参数"),
    });
    createOpen.value = false;
    message.success("策略已创建，版本 1 已冻结");
    await router.push(`/strategies/${encodeURIComponent(created.strategy_id)}`);
  } catch (e) {
    createError.value = errorText(e);
  } finally {
    createBusy.value = false;
  }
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
      策略执行在每实例 bwrap 沙箱内运行（无 DB/Redis/CTP 凭证、无网络）；启动时自动绑定当前激活交易账号，由账号环境决定仿真/实盘，绑定实盘账号还需管理员开通实盘权限。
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
              <div class="strategy-name">{{ item.name || item.strategy_id }}</div>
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
                <n-button
                  v-if="itemSummary(item).status !== 'stopped'"
                  size="tiny"
                  type="error"
                  tertiary
                  :loading="busyStrategy === item.strategy_id"
                  @click="toggleStrategy(item, 'stop')"
                >
                  停止
                </n-button>
              </template>
              <n-button size="tiny" @click="openDetail(item)">详情</n-button>
            </div>
          </div>
        </div>
      </n-spin>
    </n-card>

    <!-- U-15 例外：内容型弹窗 720–820 档，代码编辑区取 720 下界，避免挤占代码横向空间。 -->
    <n-modal
      v-model:show="createOpen"
      preset="card"
      title="新建策略"
      :style="{ width: '720px', maxWidth: 'var(--modal-viewport-cap)' }"
    >
      <n-form label-placement="top" size="small">
        <n-form-item label="策略名称">
          <n-input v-model:value="createForm.name" placeholder="例如：15m 趋势 + 60m 过滤" />
        </n-form-item>
        <n-form-item label="品种（逗号分隔）">
          <n-input v-model:value="createForm.universe" placeholder="rb, hc" />
        </n-form-item>
        <n-form-item label="参数 schema（JSON）">
          <n-input v-model:value="createForm.schema" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" />
        </n-form-item>
        <n-form-item label="默认参数（JSON）">
          <n-input v-model:value="createForm.params" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" />
        </n-form-item>
        <n-form-item label="策略代码">
          <n-input
            v-model:value="createForm.code"
            type="textarea"
            :autosize="{ minRows: 14, maxRows: 26 }"
            class="code-input"
          />
        </n-form-item>
      </n-form>
      <n-alert v-if="createError" type="error" :bordered="false" class="create-error">
        {{ createError }}
      </n-alert>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="createOpen = false">取消</n-button>
          <n-button size="small" type="primary" :loading="createBusy" @click="submitCreate">创建</n-button>
        </n-space>
      </template>
    </n-modal>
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
  font-size: var(--page-title-size);
  font-weight: 600;
}
.page-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.page-alert {
  margin-bottom: var(--page-gap);
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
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
.create-error {
  margin-top: 8px;
}
.code-input :deep(textarea) {
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.5;
}
.num {
  font-variant-numeric: tabular-nums;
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
