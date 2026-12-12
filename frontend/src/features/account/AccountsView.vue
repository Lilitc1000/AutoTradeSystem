<script setup lang="ts">
/** 账号管理：CRUD + 连接测试 + 受控切换（M3-e1 / B-016）。
 *
 *  B-014：账号环境三态（LIVE/SIM/UNKNOWN）由用户创建时显式选择，系统不按前置/BrokerID 推断。
 *  - 新建默认 UNKNOWN（按实盘 fail-closed），只有选 SIM/LIVE 才提交 environment；
 *  - 卡片展示声明环境 + 只读 effective_environment + environment_warning（仅提示，不阻断）。
 *
 *  环境不可变（B-014 / inventory §8.3.1）：
 *  - 编辑表单环境只读，保存不提交 environment（类型层已禁止）；
 *  - 仅管理员可见“纠正环境”入口，弹窗内选择 SIM/LIVE + 原因二次确认；
 *  - 有绑定实例时后端 409、非管理员 403，错误渲染在弹窗内。owner 无入口。
 *
 *  B-016：切换前先调只读 switch-preflight。
 *  - 有活动策略实例：阻断式确认，只有显式“让实例转入保护并切换”才传 stop_instances=true；
 *  - 旧账号仍有持仓/挂单/保护单/待执行减仓信号：强提示不迁移，切换后旧账号转 retained
 *    继续在线保护（W-MA-A/B），不再提示“切回旧账号自行处理”；
 *  - 预检不可用：提示“无法确认，请自行核对”，仍允许切换；
 *  - 容量（MD_CAPACITY）或 owner 禁用：阻断切换并给中文下一步（W-MA-E）；
 *  不自动重启实例，也不迁移/撤销旧账号持仓与挂单。
 *
 *  admin 默认只看自己的账号；owner 筛选（仅 admin）显式切换查看他人账号。
 *  - 默认请求不带 owner_id（服务端默认自有）；筛选他人时显式传 owner_id；
 *  - 普通用户不渲染 owner 筛选，也不传 owner_id；
 *  - 后端尚未支持 owner_id 时，前端按 owner_id 字段做同口径过滤兜底，避免混显。
 *
 *  R-25 账号认证开关（auth_required）：
 *  - 新建/编辑表单提供开关，默认开启（SimNow 等看穿式认证；AppID/AuthCode 必填）；
 *  - 关闭后 AppID/AuthCode 可为空（NSight 等），新建时会清空 SimNow 预填值；
 *  - 编辑回显开关；AppID 清空并保存=清除，AuthCode 留空=不修改；
 *  - false→true 且库内无认证码时前端提示补填（后端也会 422），不按 BrokerID 猜测。
 *
 *  展示层拆分：列表行 / 表单 / 切换弹窗 / 纠正弹窗分别在 `components/`。
 */
import { computed, onMounted, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NSelect,
  NSpace,
  NSpin,
  useMessage,
} from "naive-ui";
import ReconciliationCard from "../../components/ReconciliationCard.vue";
import {
  accountsApi,
  type AccountPayload,
  type AccountUpdatePayload,
  type EnvironmentCorrection,
  type SwitchPreflight,
  type TradeAccountView,
} from "../../api/accounts";
import { ApiAbortError } from "../../api/client";
import {
  reconciliationApi,
  type ReconciliationView,
} from "../../api/reconciliation";
import { myActiveAccountId } from "../../lib/accountUsage";
import {
  activateNotice,
  retainedAfterSwitch,
  switchBlockedInfo,
} from "../../lib/accountSwitch";
import { errorText } from "../../lib/errors";
import { useAccountStore } from "../../stores/account";
import { useAuthStore } from "../../stores/auth";
import { useOwnerScopeStore } from "../../stores/ownerScope";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import { useTradingStore } from "../../stores/trading";
import AccountCorrectionModal from "./components/AccountCorrectionModal.vue";
import AccountFormCard from "./components/AccountFormCard.vue";
import AccountRow from "./components/AccountRow.vue";
import AccountSwitchModal from "./components/AccountSwitchModal.vue";
import { friendlyError } from "./lib/accountError";

const accounts = ref<TradeAccountView[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
/** 账号名称表是否已成功加载：对账明细只有在 loaded 后才允许判“已删除账号”，
 *  否则列表未就绪/加载失败时会把已有账号误判成已删除。 */
const accountsLoaded = ref(false);
const testing = ref<number | null>(null); // 正在测试的账号 id
/** 连接测试在途请求：用户可主动取消等待（U-07），不改变柜台侧语义。 */
let _testController: AbortController | null = null;
const showForm = ref(false);
/** 编辑中的账号；null = 新建。 */
const editingRow = ref<TradeAccountView | null>(null);
/** 每次打开表单自增：强制表单组件按 editingRow 重置。 */
const formKey = ref(0);
const store = useTradeAccountsStore();
const accountStore = useAccountStore();
const tradingStore = useTradingStore();
const auth = useAuthStore();
const message = useMessage();
const isAdmin = computed(() => auth.user?.role === "admin");

/** 当前登录用户 id（/me）；缺失时归属未知，不得把 is_active 当“使用中”。 */
const myId = computed(() => auth.user?.id ?? null);
/** 归属未知且列表非空：提示刷新，避免误认他人账号为当前使用中。 */
const ownerUnknown = computed(() => myId.value === null && accounts.value.length > 0);
/** 我的唯一激活账号：只有它显示“使用中”，他人 active 显示“其他用户使用中”。 */
const myActiveId = computed(() => myActiveAccountId(accounts.value, myId.value));

/* ---------------- owner 作用域（共享 store，仅 admin） ---------------- */

const scope = useOwnerScopeStore();
/** 快速切换 owner 时丢弃旧响应，避免“新筛选 + 旧列表”。 */
let _refreshSeq = 0;
/** 是否正在查看自己的账号：只有本人域允许“设为使用”、编辑、纠正环境、删除；
 *  查看他人 owner 时整卡只读，函数内另有 guard 兜底。普通用户恒为本人域。 */
const viewingOwn = computed(() => !scope.viewingOther);
/** 新建账号只能落在当前用户；admin 查看他人时隐藏入口，避免创建后不可见。
 *  普通用户没有 owner 筛选，始终可创建（后端仍按会话 user.id 落归属）。 */
const canCreate = computed(() => (isAdmin.value ? viewingOwn.value : true));
/** 下拉值：本人用 myId 表示（store.ownerId=null 等价于本人）。 */
const ownerFilterValue = computed(() => scope.ownerId ?? myId.value);
/** 空态文案：区分“自己还没账号”和“该 owner 没账号”。 */
const emptyText = computed(() =>
  viewingOwn.value ? "暂无账号——添加 SimNow 账号开始" : "该用户暂无交易账号",
);

/* ---------------- 对账状态（只读；后端当前仅管理员可读） ----------------
 *
 *  - 不提供任何“放行/忽略差异”入口；这里只展示后端 fail-closed 结果；
 *  - owner 作用域与账号列表同口径：本人不带 owner_id，查看他人时显式传；
 *  - 切换 owner 先清空旧数据，禁止把上一个 owner 的对账结果套到新作用域；
 *  - 非管理员 403：前端不请求、不渲染（权限真相源在后端）。
 */
const reconcile = ref<ReconciliationView | null>(null);
const reconcileLoading = ref(false);
const reconcileError = ref<string | null>(null);
/** 快速切换 owner 时丢弃旧响应，避免“新 owner + 旧对账”。 */
let _reconcileSeq = 0;

/** 账号 id → 名称（V18：明细里只显示账号名，不显示内部 id）。 */
const reconcileAccountNames = computed<Record<number, string>>(() => {
  const names: Record<number, string> = {};
  for (const row of accounts.value) names[row.id] = row.name;
  return names;
});

const reconcileScopeLabel = computed(() =>
  scope.viewingOther
    ? `只读查看 ${scope.ownerName ?? "他人账号"} 的账号`
    : "本人账号",
);

async function refreshReconciliation(): Promise<void> {
  if (!isAdmin.value) {
    _reconcileSeq += 1;
    reconcile.value = null;
    reconcileError.value = null;
    reconcileLoading.value = false;
    return;
  }
  const seq = ++_reconcileSeq;
  reconcileLoading.value = true;
  reconcileError.value = null;
  try {
    // 不传 account_id：账号页展示当前 owner 的逐账号明细 + 聚合结论。
    const data = await reconciliationApi.get({ ownerId: scope.ownerId });
    if (seq !== _reconcileSeq) return;
    reconcile.value = data;
  } catch (e) {
    if (seq !== _reconcileSeq) return;
    reconcileError.value = errorText(e);
  } finally {
    if (seq === _reconcileSeq) reconcileLoading.value = false;
  }
}

function onOwnerScopeChange(value: number): void {
  void scope.select(value);
}

/** /me 失败/超时后重试身份，成功后再刷新账号列表。 */
async function retryIdentity(): Promise<void> {
  await auth.retryMe();
  if (typeof auth.user?.id === "number") await refresh();
}

// 顶栏切换器改的是共享 store；账号页按自己的 owner 作用域重新拉取，
// 不能直接复制 store.accounts——那会把 admin 的“我的账号”视图覆盖成全量列表。
watch(
  () => store.activeId,
  () => {
    void refresh();
  },
);
// 账号页/全局筛选切换 owner：清空旧列表再按新作用域拉取。
watch(
  () => scope.ownerId,
  () => {
    accounts.value = [];
    error.value = null;
    void refresh();
  },
);
// 对账卡：仅 admin 请求；owner 切换时先清空，避免旧 owner 的对账结果串到新作用域。
watch(
  [isAdmin, () => scope.ownerId],
  ([admin]) => {
    if (!admin) {
      _reconcileSeq += 1;
      reconcile.value = null;
      reconcileError.value = null;
      reconcileLoading.value = false;
      return;
    }
    reconcile.value = null;
    reconcileError.value = null;
    void refreshReconciliation();
  },
  { immediate: true },
);
// /me 迟到成功：加载 owner 候选（普通用户 store 内部直接忽略）。
watch(myId, (id) => {
  if (id === null) return;
  void scope.loadUsers();
});

async function refresh() {
  const seq = ++_refreshSeq;
  loading.value = true;
  error.value = null;
  // 重新拉取期间名称表视为未就绪：避免旧作用域名称/缺失 id 被当成“已删除账号”。
  accountsLoaded.value = false;
  // 本人默认不传 owner_id（服务端默认自有）；admin 显式查看他人时才传。
  const ownerId = scope.ownerId;
  try {
    const response = await accountsApi.list(ownerId !== null ? { ownerId } : {});
    if (seq !== _refreshSeq) return;
    // 后端已按 owner 收窄；这里再按同一口径过滤，防止旧响应混入其他 owner。
    accounts.value =
      ownerId !== null
        ? response.accounts.filter((row) => row.owner_id === ownerId)
        : response.accounts;
    accountsLoaded.value = true;
    // 不把筛选结果写回顶栏 store：store 始终是“我的账号”，筛选他人不得影响交易上下文。
  } catch (e) {
    if (seq !== _refreshSeq) return;
    accounts.value = [];
    accountsLoaded.value = false;
    error.value = friendlyError(e);
  } finally {
    if (seq === _refreshSeq) loading.value = false;
  }
}

function openCreate() {
  editingRow.value = null;
  error.value = null;
  formKey.value += 1;
  showForm.value = true;
}

function openEdit(row: TradeAccountView) {
  // 只读作用域兜底：查看他人账号时不得打开编辑表单（按钮已隐藏，防程序调用）。
  if (!viewingOwn.value) return;
  editingRow.value = row;
  error.value = null;
  formKey.value += 1;
  showForm.value = true;
}

function closeForm() {
  showForm.value = false;
  editingRow.value = null;
  error.value = null;
}

function onFormError(text: string): void {
  error.value = text;
}

/** 表单校验通过后提交；API 调用与页面错误渲染留在本页。 */
async function save(payload: AccountPayload | AccountUpdatePayload, editingId: number | null) {
  error.value = null;
  try {
    if (editingId !== null) {
      await accountsApi.update(editingId, payload as AccountUpdatePayload);
    } else {
      await accountsApi.create(payload as AccountPayload);
    }
    showForm.value = false;
    editingRow.value = null;
    await refresh();
    await store.load(); // 顶栏切换器同步（免刷新）
  } catch (e) {
    error.value = friendlyError(e);
  }
}

/* ---------------- 管理员环境纠正（环境不可变） ---------------- */

const correctOpen = ref(false);
const correctTarget = ref<TradeAccountView | null>(null);
const correctKey = ref(0);
const correcting = ref(false);
const correctError = ref<string | null>(null);

/** 仅 admin 调用；owner 不渲染入口，后端也会 403。 */
function openCorrection(row: TradeAccountView) {
  // 只读作用域兜底：查看他人账号时连管理员也不得发起纠正（按钮已隐藏，防程序调用）。
  if (!isAdmin.value || !viewingOwn.value) return;
  correctTarget.value = row;
  correctError.value = null;
  correctKey.value += 1;
  correctOpen.value = true;
}

function closeCorrection() {
  correctOpen.value = false;
  correctTarget.value = null;
  correctError.value = null;
}

async function submitCorrection(environment: EnvironmentCorrection, reason: string) {
  const target = correctTarget.value;
  if (!target || correcting.value) return;
  correcting.value = true;
  correctError.value = null;
  try {
    await accountsApi.correctEnvironment(target.id, { environment, reason });
    correctOpen.value = false;
    correctTarget.value = null;
    await refresh();
    await store.load();
    message.success("账号环境已纠正");
  } catch (e) {
    // 403（非 admin）/409（有绑定实例）由 API 层取出可读 message。
    correctError.value = friendlyError(e);
  } finally {
    correcting.value = false;
  }
}

/* ---------------- 受控切换（B-016） ---------------- */

const switchOpen = ref(false);
const switchTarget = ref<TradeAccountView | null>(null);
const preflight = ref<SwitchPreflight | null>(null);
const preflightLoading = ref(false);
const switching = ref(false);
/** 弹窗内写操作错误必须渲染在弹窗内，页面级 n-alert 会被遮罩挡住（F-30）。 */
const switchError = ref<string | null>(null);
/** W-MA-A：容量/owner 禁用才阻断；旧账号敞口不阻断，转在线保护。 */
const switchBlock = computed(() =>
  preflight.value ? switchBlockedInfo(preflight.value) : null,
);
const switchBlocked = computed(() => switchBlock.value !== null);

function resetSwitch() {
  switchTarget.value = null;
  preflight.value = null;
  switchError.value = null;
}

function closeSwitch() {
  switchOpen.value = false;
  resetSwitch();
}

/** 点“设为使用”：先预检；无风险直接切换，有风险弹确认框。 */
async function requestActivate(row: TradeAccountView) {
  // 只读作用域兜底：查看他人账号时不得发起切换（按钮已隐藏，防程序/键盘调用）。
  if (!viewingOwn.value) return;
  if (row.is_active || switching.value) return;
  error.value = null;
  switchError.value = null;
  switchTarget.value = row;
  preflight.value = null;
  preflightLoading.value = true;
  try {
    const result = await accountsApi.switchPreflight(row.id);
    preflight.value = result;
    // 阻断（容量/owner 禁用）必须弹窗解释；有敞口/实例只确认，不阻断。
    const risky =
      switchBlockedInfo(result) !== null ||
      result.active_instances.length > 0 ||
      result.current_positions_count > 0 ||
      result.current_orders_count > 0 ||
      result.current_protective_count > 0 ||
      result.current_pending_count > 0 ||
      !result.positions_available ||
      !result.orders_available ||
      !result.protective_available ||
      !result.pending_available ||
      retainedAfterSwitch(result);
    if (risky) {
      switchOpen.value = true;
    } else {
      await performSwitch(false);
    }
  } catch (e) {
    error.value = friendlyError(e);
    resetSwitch();
  } finally {
    preflightLoading.value = false;
  }
}

/** stopInstances=true 仅由“让实例转入保护并切换”按钮显式触发；切换后不自动重启实例。 */
async function performSwitch(stopInstances: boolean) {
  const target = switchTarget.value;
  if (!target || switching.value || switchBlocked.value) return;
  switching.value = true;
  switchError.value = null;
  error.value = null;
  // 切换瞬间清空旧账号数据并作废在途请求，SSE 由 store watch 换绑新作用域。
  accountStore.reset();
  tradingStore.reset();
  try {
    const result = await accountsApi.activate(target.id, { stop_instances: stopInstances });
    switchOpen.value = false;
    resetSwitch();
    await refresh();
    await store.load();
    window.dispatchEvent(new Event("trade-account-changed"));
    message.success(activateNotice(result));
  } catch (e) {
    const text = friendlyError(e);
    // 弹窗内失败留在弹窗内；直接切换失败走页面级错误。
    if (switchOpen.value) switchError.value = text;
    else error.value = text;
    await store.load();
    window.dispatchEvent(new Event("trade-account-changed"));
  } finally {
    switching.value = false;
  }
}

async function remove(row: TradeAccountView) {
  // 只读作用域兜底：删除按钮已隐藏，但程序/键盘调用仍不得删除他人账号
  // （后端也会按 owner 拒绝；这里先在前端拦住，避免误发请求）。
  if (!viewingOwn.value) return;
  error.value = null;
  try {
    await accountsApi.remove(row.id);
    await refresh();
    await store.load(); // 删除后顶栏下拉立即消失
  } catch (e) {
    error.value = friendlyError(e);
  }
}

async function test(row: TradeAccountView) {
  // 只读作用域兜底：连接测试会向柜台发起登录，他人账号一律不得触发（按钮已隐藏，防程序调用）。
  if (!viewingOwn.value) return;
  if (testing.value !== null) return;
  error.value = null;
  testing.value = row.id;
  const controller = new AbortController();
  _testController = controller;
  try {
    const result = await accountsApi.test(row.id, controller.signal);
    await refresh();
    await store.load();
    // 测试结果是瞬时动作反馈（toast）；卡片只留“上次测试 + 时间”供回看。
    if (result.ok) message.success(result.msg);
    else message.error(result.msg);
  } catch (e) {
    if (e instanceof ApiAbortError) {
      // 取消只放弃前端等待：柜台可能仍在后台完成登录测试，结果以卡片“上次测试”为准。
      message.info("已取消等待连接测试；柜台可能仍在后台完成本次测试");
      return;
    }
    error.value = friendlyError(e);
  } finally {
    if (_testController === controller) {
      _testController = null;
      testing.value = null;
    }
  }
}

/** U-07：取消在途连接测试（仅停止等待，不撤销柜台侧已发起的测试）。 */
function cancelTest() {
  _testController?.abort();
}

onMounted(() => {
  void scope.loadUsers();
  void refresh();
});
</script>

<template>
  <n-spin :show="loading">
    <div class="page-head">
      <div>
        <div class="page-title">账号列表</div>
        <div class="page-sub">CTP 交易账号、环境与受控切换</div>
      </div>
      <n-space align="center" :size="8">
        <!-- owner 筛选只对 admin 可见；普通用户固定自有范围。 -->
        <n-select
          v-if="isAdmin && myId !== null"
          :value="ownerFilterValue"
          :options="scope.options"
          size="small"
          style="width: 190px"
          data-testid="account-owner-filter"
          @update:value="onOwnerScopeChange"
        />
        <n-button
          v-if="canCreate"
          type="primary"
          size="small"
          data-testid="account-create"
          @click="openCreate"
        >
          添加账号
        </n-button>
      </n-space>
    </div>

    <n-alert
      v-if="error"
      type="error"
      :title="error"
      closable
      data-testid="accounts-error"
      style="margin-bottom: 12px"
      @close="error = null"
    >
      <n-button size="tiny" tertiary data-testid="accounts-error-retry" @click="refresh">重试</n-button>
    </n-alert>

    <n-alert
      v-if="ownerUnknown"
      type="warning"
      :show-icon="false"
      data-testid="accounts-owner-unknown"
      style="margin-bottom: 12px"
    >
      无法确认当前用户身份（/me 未返回 id），账号归属未知，暂不标记“使用中”。
      <n-button text type="primary" size="small" data-testid="accounts-owner-retry" @click="retryIdentity">
        重试
      </n-button>
    </n-alert>

    <!-- 对账状态：只读；后端当前仅管理员可读，非 admin 不请求也不渲染。 -->
    <ReconciliationCard
      v-if="isAdmin"
      :status="reconcile"
      :loading="reconcileLoading"
      :error="reconcileError"
      :account-names="reconcileAccountNames"
      :account-names-loaded="accountsLoaded"
      :scope-label="reconcileScopeLabel"
      style="margin-bottom: var(--page-gap)"
      @refresh="refreshReconciliation"
    />

    <!-- 账号按列表行展示（名称/环境/服务窗口/测试结果/操作），不再逐账号套卡片。
         760/900 下改为两列/单列换行，不产生页面横向滚动。 -->
    <n-card class="account-list-card" style="margin-bottom: var(--page-gap)" :content-style="{ padding: 0 }">
      <div v-if="accounts.length > 0" class="account-list" role="list">
        <AccountRow
          v-for="row in accounts"
          :key="row.id"
          :row="row"
          :my-id="myId"
          :my-active-id="myActiveId"
          :viewing-own="viewingOwn"
          :is-admin="isAdmin"
          :testing="testing"
          :switch-target-id="switchTarget?.id ?? null"
          :preflight-loading="preflightLoading"
          @test="test(row)"
          @cancel-test="cancelTest"
          @edit="openEdit(row)"
          @correct="openCorrection(row)"
          @delete="remove(row)"
          @activate="requestActivate(row)"
        />
      </div>
      <n-empty v-else :description="emptyText" style="padding: 24px 0" />
    </n-card>

    <AccountFormCard
      v-if="showForm"
      :editing="editingRow"
      :open-key="formKey"
      @save="save"
      @cancel="closeForm"
      @error="onFormError"
    />

    <AccountSwitchModal
      v-model:show="switchOpen"
      :target="switchTarget"
      :preflight="preflight"
      :switching="switching"
      :error="switchError"
      :accounts="accounts"
      :block="switchBlock"
      @confirm="performSwitch"
      @close="closeSwitch"
    />

    <AccountCorrectionModal
      v-model:show="correctOpen"
      :target="correctTarget"
      :open-key="correctKey"
      :correcting="correcting"
      :error="correctError"
      @submit="submitCorrection"
      @close="closeCorrection"
    />
  </n-spin>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  margin-bottom: var(--page-gap);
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
/* P2-17 账号列表行：桌面五列（名称/环境/服务窗口/测试结果/操作）。
   列宽用 minmax(0, …) 允许收缩换行，避免 900/760 出现页面横向滚动。 */
.account-list {
  display: flex;
  flex-direction: column;
  padding: 0 16px;
}
@media (max-width: 760px) {
  .page-head { align-items: flex-start; flex-direction: column; gap: 8px; }
  .account-list { padding: 0 12px; }
}
</style>
