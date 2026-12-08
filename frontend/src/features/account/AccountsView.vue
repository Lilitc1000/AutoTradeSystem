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
 *  - 旧后端响应（stopped_instance_ids / 无 retained_after_switch）按旧语义兼容展示。
 *  不自动重启实例，也不迁移/撤销旧账号持仓与挂单。
 *
 *  P2-01：admin 默认只看自己的账号；owner 筛选（仅 admin）显式切换查看他人账号。
 *  - 默认请求不带 owner_id（服务端默认自有）；筛选他人时显式传 owner_id；
 *  - 普通用户不渲染 owner 筛选，也不传 owner_id；
 *  - 后端尚未支持 owner_id 时，前端按 owner_id 字段做同口径过滤兜底，避免混显。
 *
 *  R-25 账号认证开关（auth_required）：
 *  - 新建/编辑表单提供开关，默认开启（SimNow 等看穿式认证；AppID/AuthCode 必填）；
 *  - 关闭后 AppID/AuthCode 可为空（NSight 等），新建时会清空 SimNow 预填值；
 *  - 编辑回显开关；AppID 清空并保存=清除，AuthCode 留空=不修改；
 *  - false→true 且库内无认证码时前端提示补填（后端也会 422），不按 BrokerID 猜测。
 */
import { computed, onMounted, reactive, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NPopconfirm,
  NSelect,
  NSpace,
  NSpin,
  NSwitch,
  NTag,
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
import {
  type AccountEnvironment,
  brokerHintWarning,
  effectiveEnvironment,
  effectiveEnvironmentLabel,
  environmentLabel,
  environmentTagType,
  environmentWarningText,
  normalizeEnvironment,
  unknownEnvironmentHint,
} from "../../lib/accountEnvironment";
import {
  authRequiredFormHint,
  authRequiredLabel,
  authRequiredTagType,
  normalizeAuthRequired,
} from "../../lib/accountAuth";
import {
  accountStateDisplay,
  accountUsage,
  myActiveAccountId,
  retainedReasonHint,
  type AccountStateTagType,
  type AccountUsage,
} from "../../lib/accountUsage";
import {
  activateNotice,
  retainedAfterSwitch,
  switchBlockedInfo,
  switchRetainedText,
} from "../../lib/accountSwitch";
import { errorText } from "../../lib/errors";
import {
  DEFAULT_CTP_SESSION_PROFILE,
  CTP_SESSION_PROFILE_HINT,
  CTP_SESSION_PROFILE_OPTIONS,
  ctpSessionProfileDescription,
  ctpSessionProfileLabel,
  normalizeCtpSessionProfile,
  type CtpSessionProfile,
} from "../../lib/ctpSessionProfile";
import { useAccountStore } from "../../stores/account";
import { useAuthStore } from "../../stores/auth";
import { useOwnerScopeStore } from "../../stores/ownerScope";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import { useTradingStore } from "../../stores/trading";

/** 表单字段 → 中文名（422 校验错误翻译用） */
const FIELD_LABELS: Record<string, string> = {
  name: "账号名称",
  broker_id: "BrokerID",
  environment: "账号环境",
  ctp_session_profile: "CTP 服务窗口",
  user_id: "资金账号",
  password: "交易密码",
  auth_required: "认证开关",
  auth_code: "认证码",
  app_id: "AppID",
  md_front: "行情前置",
  trade_front: "交易前置",
};

/** FastAPI 422 detail → 一句话人话（如「账号名称」至少 1 个字符）。
 *  任何无法解析的错误都走 errorText 的中文兜底，不把 API 路径/JSON 原文展示给用户。 */
function friendlyError(e: unknown): string {
  const m = e instanceof Error ? e.message : String(e);
  const m422 = m.match(/422: (.+)$/s);
  if (!m422) return errorText(e);
  try {
    const detail = JSON.parse(m422[1]).detail as unknown;
    if (!Array.isArray(detail)) return errorText(e);
    return detail
      .map((item) => {
        const d = item as { loc?: unknown; msg?: unknown };
        const loc = Array.isArray(d.loc) ? d.loc.map(String) : [];
        const field = loc[loc.length - 1] ?? "";
        if (field === "ctp_session_profile") {
          // 后端 Pydantic 的 literal_error / Field required 统一译成可操作的中文，
          // 不展示 “Input should be 'STANDARD', 'DAY_ONLY' or 'SIMNOW_7X24'” 这类英文原文。
          return "CTP 服务窗口只能选择「标准日盘/夜盘」「仅日盘（08:55–15:16，无夜盘）」或「SimNow 7×24（16:00–次日 09:00）」";
        }
        if (field === "auth_required") {
          return "认证开关只能为开或关";
        }
        const label = FIELD_LABELS[field] ?? field;
        const msg = String(d.msg ?? "")
          .replace("String should have at least 1 character", "不能为空")
          .replace("String should have at most", "长度不能超过")
          .replace("Field required", "必填");
        return `${label}${msg.includes("不能为空") || msg.includes("必填") ? msg : `：${msg}`}`;
      })
      .join("；");
  } catch {
    return errorText(e);
  }
}

const accounts = ref<TradeAccountView[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
/** 账号名称表是否已成功加载：对账明细只有在 loaded 后才允许判“已删除账号”，
 *  否则列表未就绪/加载失败时会把已有账号误标成已删除。 */
const accountsLoaded = ref(false);
const testing = ref<number | null>(null); // 正在测试的账号 id
/** 连接测试在途请求：用户可主动取消等待（U-07），不改变柜台侧语义。 */
let _testController: AbortController | null = null;
const showForm = ref(false);
const editingId = ref<number | null>(null);
/** 编辑前的声明环境：决定是否允许改回“未设置”（后端 patch 的 null 表示不修改）。 */
const editingEnvironment = ref<AccountEnvironment>("UNKNOWN");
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

/* ---------------- P2-01 owner 作用域（共享 store，仅 admin） ---------------- */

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

function usageOf(row: TradeAccountView): AccountUsage {
  return accountUsage(row, myId.value, myActiveId.value);
}

/** 账号状态标签：ACTIVE/归属 使用中、RETAINED 保护中、IDLE 未激活。
 *  不能只看 is_active——旧账号切换后仍有敞口时仍在线保护（W-MA-A）。 */
function stateOf(row: TradeAccountView): { label: string; tagType: AccountStateTagType } {
  return accountStateDisplay(row, usageOf(row));
}

/** RETAINED 的保护原因（持仓/保护单/待执行信号/未完成委托）；其他状态为空。 */
function reasonOf(row: TradeAccountView): string | null {
  return retainedReasonHint(row);
}

/** /me 失败/超时后重试身份，成功后再刷新账号列表。 */
async function retryIdentity(): Promise<void> {
  await auth.retryMe();
  if (typeof auth.user?.id === "number") await refresh();
}

function formatTestAt(value: string | null): string {
  if (!value) return "";
  const d = new Date(value);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** 卡片实际执行的校验口径：后端字段优先，缺失时按 environment 本地兜底。 */
function effectiveLabel(row: TradeAccountView): string {
  return effectiveEnvironmentLabel(row.effective_environment ?? effectiveEnvironment(row.environment));
}

/** 未设置时额外标注 fail-closed，避免用户把“未设置”当作仿真。 */
function effectiveText(row: TradeAccountView): string {
  const suffix = normalizeEnvironment(row.environment) === "UNKNOWN" ? "（fail-closed）" : "";
  return `实际按${effectiveLabel(row)}校验${suffix}`;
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

type AccountForm = Omit<AccountPayload, "environment" | "ctp_session_profile"> & {
  environment: AccountEnvironment;
  ctp_session_profile: CtpSessionProfile;
  /** R-25：开关始终显式提交（编辑同值无副作用；省略=后端按旧值）。 */
  auth_required: boolean;
};

const form = reactive<AccountForm>({
  name: "",
  broker_id: "9999",
  environment: "UNKNOWN",
  ctp_session_profile: DEFAULT_CTP_SESSION_PROFILE,
  user_id: "",
  password: "",
  auth_required: true,
  auth_code: "0000000000000000",
  app_id: "simnow_client_test",
  md_front: "tcp://182.254.243.31:30011",
  trade_front: "tcp://182.254.243.31:30001",
});

/** 编辑前的认证开关与是否已保存认证码：
 *  - false→true 且库内无认证码时必须补填（否则后端 422）；
 *  - 原已保存认证码时留空=不修改，不强制重填。 */
const editingAuthRequired = ref(true);
const editingHasAuthCode = ref(false);
/** AuthCode 是否必填：新建且开启认证，或编辑时开启认证但库内尚无认证码。 */
const authCodeRequired = computed(
  () =>
    form.auth_required &&
    (editingId.value === null || !editingHasAuthCode.value),
);

/** 环境仅创建时可选；编辑表单只读（纠正走 admin-only 接口）。 */
const environmentOptions: Array<{ label: string; value: AccountEnvironment }> = [
  { label: "未设置（按实盘校验）", value: "UNKNOWN" },
  { label: "仿真（SimNow/TTS 等）", value: "SIM" },
  { label: "实盘（真实资金）", value: "LIVE" },
];

/** CTP 服务窗口创建/编辑均可选；同时影响行情与交易网关连接时段，不改变交易环境/权限。 */
const ctpSessionProfileOptions = CTP_SESSION_PROFILE_OPTIONS.map((option) => ({ ...option }));

const formUnknownHint = computed(() => unknownEnvironmentHint(form.environment));
const formBrokerWarning = computed(() => brokerHintWarning(form.environment, form.broker_id));

function onEnvironmentChange(value: string | number | null): void {
  form.environment = normalizeEnvironment(value);
}

function onCtpSessionProfileChange(value: string | number | null): void {
  form.ctp_session_profile = normalizeCtpSessionProfile(value);
}

/** R-25 认证开关：新建时关闭认证会清空 SimNow 预填的 AppID/AuthCode，
 *  避免把默认值误写进 NSight 账号；重新开启且为空时恢复预填。
 *  编辑时不改回显值——AppID 可清空提交，AuthCode 留空仍表示“不修改”。 */
function onAuthRequiredChange(value: boolean): void {
  form.auth_required = value;
  if (editingId.value !== null) return;
  if (!value) {
    if (form.app_id === "simnow_client_test") form.app_id = "";
    if (form.auth_code === "0000000000000000") form.auth_code = "";
  } else {
    if (!form.app_id.trim()) form.app_id = "simnow_client_test";
    if (!form.auth_code.trim()) form.auth_code = "0000000000000000";
  }
}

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
  editingId.value = null;
  editingEnvironment.value = "UNKNOWN";
  editingAuthRequired.value = true;
  editingHasAuthCode.value = false;
  error.value = null;
  Object.assign(form, {
    name: "", broker_id: "9999", environment: "UNKNOWN",
    ctp_session_profile: DEFAULT_CTP_SESSION_PROFILE,
    user_id: "", password: "",
    auth_required: true,
    auth_code: "0000000000000000", app_id: "simnow_client_test",
    md_front: "tcp://182.254.243.31:30011", trade_front: "tcp://182.254.243.31:30001",
  });
  showForm.value = true;
}

function openEdit(row: TradeAccountView) {
  // 只读作用域兜底：查看他人账号时不得打开编辑表单（按钮已隐藏，防程序调用）。
  if (!viewingOwn.value) return;
  editingId.value = row.id;
  editingEnvironment.value = normalizeEnvironment(row.environment);
  // 旧响应无 auth_required 时按 true 兜底（与后端一致）。
  editingAuthRequired.value = normalizeAuthRequired(row.auth_required);
  editingHasAuthCode.value = row.has_auth_code;
  error.value = null;
  // 只回填表单字段：不把 id/只读判定值混进 payload。
  Object.assign(form, {
    name: row.name,
    broker_id: row.broker_id,
    environment: editingEnvironment.value,
    ctp_session_profile: normalizeCtpSessionProfile(row.ctp_session_profile),
    user_id: row.user_id,
    password: "",
    auth_required: editingAuthRequired.value,
    auth_code: "",
    app_id: row.app_id,
    md_front: row.md_front,
    trade_front: row.trade_front,
  });
  showForm.value = true;
}

function closeForm() {
  showForm.value = false;
  error.value = null;
}

async function save() {
  error.value = null;
  // 新建时密码必填；编辑时密码留空 = 不修改。
  // R-25：AppID/AuthCode 的必填性跟随认证开关——开启认证时新建必填；
  // 编辑时仅在库内尚无认证码/AppID 为空（如 false→true 或原 NSight 账号）时要求补填。
  const required: Array<"name" | "user_id" | "password" | "auth_code" | "app_id"> =
    editingId.value === null ? ["name", "user_id", "password"] : ["name", "user_id"];
  if (form.auth_required) {
    if (editingId.value === null) {
      required.push("auth_code", "app_id");
    } else {
      if (!form.app_id.trim()) required.push("app_id");
      if (!editingHasAuthCode.value) required.push("auth_code");
    }
  }
  const missing = required.filter((k) => !form[k].trim());
  if (missing.length) {
    error.value = `请填写：${missing.map((k) => FIELD_LABELS[k]).join("、")}`;
    return;
  }
  try {
    // “未设置”等价于不提交 environment，由后端落 UNKNOWN（按实盘 fail-closed）。
    const environment = form.environment === "UNKNOWN" ? null : form.environment;
    if (editingId.value !== null) {
      // 环境不可变：编辑永不提交 environment（即使是同值/旧表单回显）。
      const patch: AccountUpdatePayload = {
        name: form.name,
        broker_id: form.broker_id,
        ctp_session_profile: form.ctp_session_profile,
        user_id: form.user_id,
        password: form.password,
        // 显式提交开关：同值无副作用；false→true 时会触发后端补填校验。
        auth_required: form.auth_required,
        auth_code: form.auth_code,
        // AppID 可回显编辑：关闭认证时清空即提交空串，由后端落空。
        app_id: form.app_id,
        md_front: form.md_front,
        trade_front: form.trade_front,
      };
      // 空值不提交：密码/认证码留空 = 不修改。后端对显式空串/纯空白返回 422，
      // 纯空白视为“留空”；认证码本身可能含前后空格，只用 trim 判断是否留空。
      if (!patch.password) delete patch.password;
      if (!patch.auth_code?.trim()) delete patch.auth_code;
      await accountsApi.update(editingId.value, patch);
    } else {
      const payload: AccountPayload = {
        name: form.name,
        broker_id: form.broker_id,
        ctp_session_profile: form.ctp_session_profile,
        user_id: form.user_id,
        password: form.password,
        auth_required: form.auth_required,
        // 关闭认证时空串原样提交（后端归一为空且不加密）。
        auth_code: form.auth_code,
        app_id: form.app_id,
        md_front: form.md_front,
        trade_front: form.trade_front,
        ...(environment ? { environment } : {}),
      };
      await accountsApi.create(payload);
    }
    showForm.value = false;
    await refresh();
    await store.load(); // 顶栏切换器同步（免刷新）
  } catch (e) {
    error.value = friendlyError(e);
  }
}

/* ---------------- 管理员环境纠正（环境不可变） ---------------- */

const correctOpen = ref(false);
const correctTarget = ref<TradeAccountView | null>(null);
const correctForm = reactive<{ environment: EnvironmentCorrection; reason: string }>({
  environment: "SIM",
  reason: "",
});
const correcting = ref(false);
const correctError = ref<string | null>(null);

const correctionOptions: Array<{ label: string; value: EnvironmentCorrection }> = [
  { label: "仿真（SimNow/TTS 等）", value: "SIM" },
  { label: "实盘（真实资金）", value: "LIVE" },
];

function onCorrectionEnvironmentChange(value: string | number | null): void {
  const env = normalizeEnvironment(value);
  correctForm.environment = env === "LIVE" ? "LIVE" : "SIM";
}

/** 仅 admin 调用；owner 不渲染入口，后端也会 403。 */
function openCorrection(row: TradeAccountView) {
  // 只读作用域兜底：查看他人账号时连管理员也不得发起纠正（按钮已隐藏，防程序调用）。
  if (!isAdmin.value || !viewingOwn.value) return;
  const current = normalizeEnvironment(row.environment);
  correctTarget.value = row;
  correctForm.environment = current === "LIVE" ? "LIVE" : "SIM";
  correctForm.reason = "";
  correctError.value = null;
  correctOpen.value = true;
}

function closeCorrection() {
  correctOpen.value = false;
  correctTarget.value = null;
  correctError.value = null;
}

async function submitCorrection() {
  const target = correctTarget.value;
  if (!target || correcting.value) return;
  if (!correctForm.reason.trim()) {
    correctError.value = "请填写纠正原因";
    return;
  }
  correcting.value = true;
  correctError.value = null;
  try {
    await accountsApi.correctEnvironment(target.id, {
      environment: correctForm.environment,
      reason: correctForm.reason.trim(),
    });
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

const switchActiveCount = computed(() => preflight.value?.active_instances.length ?? 0);
const switchPositions = computed(() => preflight.value?.current_positions_count ?? 0);
const switchOrders = computed(() => preflight.value?.current_orders_count ?? 0);
const switchProtective = computed(() => preflight.value?.current_protective_count ?? 0);
const switchPending = computed(() => preflight.value?.current_pending_count ?? 0);
const switchDataUnavailable = computed(
  () =>
    !!preflight.value &&
    (!preflight.value.positions_available ||
      !preflight.value.orders_available ||
      preflight.value.protective_available === false ||
      preflight.value.pending_available === false),
);
/** W-MA-A：容量/owner 禁用才阻断；旧账号敞口不阻断，转在线保护。 */
const switchBlock = computed(() =>
  preflight.value ? switchBlockedInfo(preflight.value) : null,
);
const switchBlocked = computed(() => switchBlock.value !== null);
/** 切换后旧账号处理说明（旧响应无该字段时返回 null，不猜测）。 */
const switchRetainedHint = computed(() =>
  preflight.value ? switchRetainedText(preflight.value) : null,
);
const switchRetained = computed(() =>
  preflight.value ? retainedAfterSwitch(preflight.value) : false,
);
/** capacity_ok 的可见化：旧响应无该字段时不显示，避免伪造容量结论。 */
const switchCapacityText = computed(() => {
  const p = preflight.value;
  if (!p || typeof p.capacity_ok !== "boolean") return null;
  const projected = typeof p.projected_md_sessions === "number" ? p.projected_md_sessions : "—";
  return `切换后预计占用 ${projected} 个账号行情会话：${p.capacity_ok ? "容量充足" : "容量不足"}`;
});
const switchCurrentName = computed(() => {
  const id = preflight.value?.current_account_id ?? null;
  if (id === null) return "无激活账号";
  // V18：界面不暴露内部账号 ID；找不到名称时给可操作的兜底文案。
  return accounts.value.find((item) => item.id === id)?.name || "未知账号（请刷新后重试）";
});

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
      (result.current_protective_count ?? 0) > 0 ||
      (result.current_pending_count ?? 0) > 0 ||
      !result.positions_available ||
      !result.orders_available ||
      result.protective_available === false ||
      result.pending_available === false ||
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
  // W3-02：切换瞬间清空旧账号数据并作废在途请求，SSE 由 store watch 换绑新作用域。
  accountStore.reset();
  tradingStore.reset();
  try {
    const result = await accountsApi.activate(target.id, { stop_instances: stopInstances });
    // W-MA-E 兼容：新后端返回 draining_instance_ids（转保护执行），
    // 旧后端返回 stopped_instance_ids（已停止）；提示文案由纯函数统一生成。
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
        <!-- P2-01：owner 筛选只对 admin 可见；普通用户固定自有范围。 -->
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

    <!-- P2-17：账号按列表行展示（名称/环境/服务窗口/测试结果/操作），不再逐账号套卡片。
         760/900 下改为两列/单列换行，不产生页面横向滚动。 -->
    <n-card class="account-list-card" style="margin-bottom: var(--page-gap)" :content-style="{ padding: 0 }">
      <div v-if="accounts.length > 0" class="account-list" role="list">
        <div
          v-for="row in accounts"
          :key="row.id"
          class="account-row"
          role="listitem"
          data-testid="account-row"
          :data-account-id="row.id"
          :data-account-name="row.name"
        >
          <div class="cell cell-name">
            <b class="account-name">{{ row.name }}</b>
            <n-space align="center" :size="6" class="tag-line">
              <n-tag
                :type="stateOf(row).tagType"
                size="small"
                data-testid="account-state"
                :data-runtime-state="row.runtime_state ?? 'UNKNOWN'"
              >
                {{ stateOf(row).label }}
              </n-tag>
              <!-- R-25：认证开关；旧响应缺失按 true（认证必填）展示。 -->
              <n-tag
                size="small"
                :type="authRequiredTagType(row.auth_required)"
                data-testid="account-auth-required-tag"
                :data-auth-required="normalizeAuthRequired(row.auth_required)"
              >
                {{ authRequiredLabel(row.auth_required) }}
              </n-tag>
            </n-space>
            <span
              v-if="reasonOf(row)"
              class="dim"
              data-testid="account-retained-reasons"
              :data-runtime-state-available="row.runtime_state_available ?? null"
            >
              {{ reasonOf(row) }}
            </span>
          </div>

          <div class="cell cell-env">
            <span class="cell-label">环境</span>
            <n-tag
              size="small"
              :type="environmentTagType(row.environment)"
              data-testid="account-env-tag"
            >
              {{ environmentLabel(row.environment) }}
            </n-tag>
            <span class="dim" data-testid="account-env-effective">{{ effectiveText(row) }}</span>
            <n-alert
              v-if="unknownEnvironmentHint(row.environment)"
              type="warning"
              :bordered="false"
              :show-icon="false"
              class="env-warning"
              data-testid="account-env-unknown-warning"
            >
              {{ unknownEnvironmentHint(row.environment) }}
            </n-alert>
            <n-alert
              v-if="environmentWarningText(row.environment_warning)"
              type="warning"
              :bordered="false"
              :show-icon="false"
              class="env-warning"
              data-testid="account-env-warning"
            >
              {{ environmentWarningText(row.environment_warning) }}
            </n-alert>
          </div>

          <div class="cell cell-session" data-testid="account-ctp-session">
            <span class="cell-label">服务窗口</span>
            <span>{{ ctpSessionProfileLabel(row.ctp_session_profile) }}</span>
          </div>

          <div class="cell cell-test">
            <span class="cell-label">测试结果</span>
            <template v-if="row.last_test_ok !== null">
              <n-tag :type="row.last_test_ok ? 'success' : 'error'" size="small">
                {{ row.last_test_ok ? "上次测试通过" : "上次测试失败" }}
              </n-tag>
              <span class="dim test-msg">
                {{ row.last_test_msg || "—" }}
                <span v-if="row.last_test_at"> · {{ formatTestAt(row.last_test_at) }}</span>
              </span>
            </template>
            <span v-else class="dim">未测试</span>
          </div>

          <div class="cell cell-actions">
            <!-- 连接测试会向柜台发起登录：查看他人账号时隐藏，test() 内另有 guard。 -->
            <n-button
              v-if="viewingOwn"
              size="small"
              data-testid="account-test"
              :loading="testing === row.id"
              :disabled="testing !== null && testing !== row.id"
              @click="test(row)"
            >
              连接测试
            </n-button>
            <n-button
              v-if="testing === row.id"
              size="small"
              tertiary
              data-testid="account-test-cancel"
              @click="cancelTest"
            >
              取消测试
            </n-button>
            <!-- 只能把自己的账号设为使用；查看他人账号时只读，避免 activate 404。 -->
            <n-button
              v-if="usageOf(row) === 'inactive' && row.owner_id === myId"
              size="small"
              type="primary"
              ghost
              data-testid="account-activate"
              :loading="preflightLoading && switchTarget?.id === row.id"
              @click="requestActivate(row)"
            >
              设为使用
            </n-button>
            <n-button
              v-if="viewingOwn"
              size="small"
              data-testid="account-edit"
              @click="openEdit(row)"
            >
              编辑
            </n-button>
            <n-button
              v-if="isAdmin && viewingOwn"
              size="small"
              data-testid="account-correct-environment"
              @click="openCorrection(row)"
            >
              纠正环境
            </n-button>
            <!-- 删除不可撤销：二次确认必须说明停实例、取消 PENDING、清空历史归属。
                 查看他人账号时整块隐藏，remove() 内另有 guard。 -->
            <n-popconfirm
              v-if="viewingOwn"
              type="warning"
              :show-icon="true"
              positive-text="确认删除"
              negative-text="取消"
              data-testid="account-delete-popconfirm"
              @positive-click="remove(row)"
            >
              <template #trigger>
                <n-button size="small" type="error" ghost data-testid="account-delete">
                  删除
                </n-button>
              </template>
              <div class="delete-confirm" data-testid="account-delete-confirm">
                <div>删除账号「{{ row.name }}」后将：</div>
                <ul>
                  <li>停止该账号绑定的策略实例（运行中的实例将转入保护并停止）；</li>
                  <li>取消该账号下所有 PENDING 待执行信号；</li>
                  <li>清空该账号的历史归属（订单/成交/权益记录不再归属此账号）。</li>
                </ul>
                <div class="dim">此操作不可撤销，确认删除？</div>
              </div>
            </n-popconfirm>
          </div>
        </div>
      </div>
      <n-empty v-else :description="emptyText" style="padding: 24px 0" />
    </n-card>

    <n-card v-if="showForm" class="form-card" :title="editingId !== null ? '编辑账号' : '添加账号'">
      <n-form label-placement="left" label-width="110">
        <n-form-item label="名称">
          <n-input
            v-model:value="form.name"
            placeholder="如：SimNow 主账号"
            data-testid="account-name"
          />
        </n-form-item>
        <n-form-item label="BrokerID">
          <n-input v-model:value="form.broker_id" placeholder="9999" data-testid="account-broker-id" />
        </n-form-item>
        <n-form-item label="账号环境">
          <template v-if="editingId === null">
            <!-- 控件、说明、告警必须纵向堆叠：n-form-item 内容区是 flex 行，
                 同层放置会被挤成并排窄列（U-15 760 下尤其明显）。 -->
            <div class="field-stack">
              <n-select
                :value="form.environment"
                :options="environmentOptions"
                data-testid="account-environment"
                @update:value="onEnvironmentChange"
              />
              <span class="form-hint dim">
                环境由账号所有者创建时显式选择，系统不按前置地址或 BrokerID 自动判断；未设置按实盘 fail-closed 校验。创建后不可修改。选择仿真前请确认该账号确为仿真柜台（常见 SimNow/TTS）。
              </span>
              <n-alert
                v-if="formUnknownHint"
                type="warning"
                :bordered="false"
                :show-icon="false"
                class="env-form-alert"
                data-testid="account-env-form-unknown"
              >
                {{ formUnknownHint }}
              </n-alert>
              <n-alert
                v-if="formBrokerWarning"
                type="warning"
                :bordered="false"
                class="env-form-alert"
                data-testid="account-env-form-warning"
              >
                {{ formBrokerWarning }}（可继续保存，系统仍按仿真校验）
              </n-alert>
            </div>
          </template>
          <template v-else>
            <n-space align="center">
              <n-tag
                size="small"
                :type="environmentTagType(form.environment)"
                data-testid="account-env-readonly"
              >
                {{ environmentLabel(form.environment) }}
              </n-tag>
              <span class="dim" data-testid="account-env-readonly-hint">
                环境创建后不可修改（避免绑定实例运行中 SIM→LIVE）；如需纠正请联系管理员。
              </span>
            </n-space>
          </template>
        </n-form-item>
        <n-form-item label="CTP 服务窗口">
          <div class="field-stack">
            <n-select
              :value="form.ctp_session_profile"
              :options="ctpSessionProfileOptions"
              data-testid="account-ctp-session-select"
              @update:value="onCtpSessionProfileChange"
            />
            <span class="form-hint dim" data-testid="account-ctp-session-hint">
              {{ CTP_SESSION_PROFILE_HINT }}
              {{ ctpSessionProfileDescription(form.ctp_session_profile) }}
            </span>
          </div>
        </n-form-item>
        <n-form-item label="投资者账号">
          <n-input
            v-model:value="form.user_id"
            placeholder="SimNow user_id"
            data-testid="account-user-id"
          />
        </n-form-item>
        <n-form-item label="交易密码">
          <n-input
            v-model:value="form.password"
            type="password"
            show-password-on="click"
            :placeholder="editingId !== null ? '留空则不修改' : '交易密码'"
            data-testid="account-password"
          />
        </n-form-item>
        <n-form-item label="需要看穿式认证">
          <div class="field-stack">
            <n-switch
              :value="form.auth_required"
              data-testid="account-auth-required"
              @update:value="onAuthRequiredChange"
            />
            <span class="form-hint dim" data-testid="account-auth-required-hint">
              {{ authRequiredFormHint(form.auth_required) }}
            </span>
            <span
              v-if="editingId !== null"
              class="form-hint dim"
              data-testid="account-auth-required-edit-hint"
            >
              AppID 清空并保存会清除已保存值；AuthCode 留空表示不修改已保存认证码。
            </span>
          </div>
        </n-form-item>
        <n-form-item label="AuthCode" :required="authCodeRequired">
          <n-input
            v-model:value="form.auth_code"
            :placeholder="
              editingId !== null
                ? '留空则不修改'
                : form.auth_required
                  ? 'SimNow 填 0000000000000000'
                  : '可留空（已关闭认证）'
            "
            data-testid="account-auth-code"
          />
          <span
            v-if="editingId !== null"
            class="form-hint dim"
            data-testid="account-auth-code-hint"
          >
            留空则不修改已保存的认证码；填写则覆盖。
          </span>
        </n-form-item>
        <n-form-item label="AppID" :required="form.auth_required">
          <div class="field-stack">
            <n-input
              v-model:value="form.app_id"
              :placeholder="form.auth_required ? 'simnow_client_test' : '可留空（已关闭认证）'"
              data-testid="account-app-id"
            />
          </div>
        </n-form-item>
        <n-form-item label="行情前置">
          <n-input v-model:value="form.md_front" placeholder="tcp://..." data-testid="account-md-front" />
        </n-form-item>
        <n-form-item label="交易前置">
          <div class="field-stack">
            <n-input
              v-model:value="form.trade_front"
              placeholder="tcp://..."
              data-testid="account-trade-front"
            />
            <span class="form-hint dim">
              SimNow 仿真 30011/30001 仅交易时段可用；随时测试请用 7x24（40011/40001）
            </span>
          </div>
        </n-form-item>
        <n-form-item>
          <n-space>
            <n-button type="primary" data-testid="account-save" @click="save">
              保存（密码加密存储）
            </n-button>
            <n-button data-testid="account-cancel" @click="closeForm">取消</n-button>
          </n-space>
        </n-form-item>
      </n-form>
    </n-card>

    <n-modal
      :show="switchOpen"
      preset="card"
      title="切换交易账号"
      style="width: var(--modal-w-md); max-width: var(--modal-viewport-cap)"
      data-testid="account-switch-modal"
      @update:show="(value: boolean) => (value ? (switchOpen = true) : closeSwitch())"
    >
      <n-space vertical :size="12">
        <n-alert
          v-if="switchError"
          key="switch-error"
          type="error"
          :bordered="false"
          data-testid="account-switch-error"
        >
          {{ switchError }}
        </n-alert>
        <n-alert
          v-if="switchBlock"
          key="switch-blocked"
          type="error"
          :bordered="false"
          data-testid="account-switch-blocked"
        >
          <b>{{ switchBlock.title }}</b>
          <div style="margin-top: 4px">{{ switchBlock.hint }}</div>
        </n-alert>
        <span key="switch-context">
          即将从 <b>{{ switchCurrentName }}</b> 切换到
          <b>{{ switchTarget?.name }}</b>。切换后，新订单与新策略实例默认使用目标账号；旧账号不会被强制断开。
        </span>
        <n-alert
          key="switch-policy"
          type="info"
          :bordered="false"
          data-testid="account-switch-policy"
        >
          切换只影响新订单默认账号：旧账号有敞口时继续在线保护；旧账号未执行的 OPEN 待执行信号会被取消，CLOSE 减仓信号与保护单保留。
        </n-alert>
        <span
          v-if="switchCapacityText"
          key="switch-capacity"
          class="dim"
          data-testid="account-switch-capacity"
        >
          {{ switchCapacityText }}
        </span>
        <n-alert
          v-if="switchActiveCount > 0"
          key="switch-active-instances"
          type="warning"
          :bordered="false"
          data-testid="account-switch-active-instances"
        >
          有 {{ switchActiveCount }} 个策略实例正在运行。切换后旧实例将转入保护执行（DRAINING）：不再产生新开仓，未执行的 OPEN 待执行信号会被取消；CLOSE 减仓信号与保护单继续执行。之后需在新账号手动启动新实例。
        </n-alert>
        <n-alert
          v-if="switchPositions > 0 || switchOrders > 0 || switchProtective > 0 || switchPending > 0"
          key="switch-old-account-data"
          type="warning"
          :bordered="false"
          data-testid="account-switch-old-account-data"
        >
          旧账号仍有 {{ switchPositions }} 个持仓 / {{ switchOrders }} 个挂单<template
            v-if="switchProtective > 0"
          > / {{ switchProtective }} 个保护单</template><template v-if="switchPending > 0">
            / {{ switchPending }} 个待执行减仓信号</template>；不会迁移到新账号，切换后由旧账号继续在线保护（减仓、撤单、对账），无需切回旧账号自行处理。
        </n-alert>
        <n-alert
          v-if="switchRetainedHint"
          key="switch-retained"
          :type="switchRetained ? 'warning' : 'info'"
          :bordered="false"
          data-testid="account-switch-retained"
        >
          {{ switchRetainedHint }}
        </n-alert>
        <n-alert
          v-if="switchDataUnavailable"
          key="switch-data-unavailable"
          type="warning"
          :bordered="false"
          data-testid="account-switch-data-unavailable"
        >
          无法确认旧账号持仓/挂单，请自行核对；保护单与待执行信号也可能存在。
        </n-alert>
      </n-space>
      <template #footer>
        <n-space justify="end">
          <n-button
            v-if="switchBlocked"
            key="blocked-close"
            size="small"
            type="primary"
            data-testid="account-switch-blocked-close"
            @click="closeSwitch"
          >
            知道了
          </n-button>
          <template v-else>
            <n-button
              key="cancel"
              size="small"
              data-testid="account-switch-cancel"
              @click="closeSwitch"
            >
              取消
            </n-button>
            <n-button
              v-if="switchActiveCount > 0"
              key="drain-instances"
              size="small"
              type="warning"
              :loading="switching"
              data-testid="account-switch-stop-instances"
              @click="performSwitch(true)"
            >
              让实例转入保护并切换
            </n-button>
            <n-button
              v-else
              key="confirm"
              size="small"
              type="primary"
              :loading="switching"
              data-testid="account-switch-confirm"
              @click="performSwitch(false)"
            >
              仍要切换
            </n-button>
          </template>
        </n-space>
      </template>
    </n-modal>

    <n-modal
      :show="correctOpen"
      preset="card"
      title="纠正账号环境"
      style="width: var(--modal-w-md); max-width: var(--modal-viewport-cap)"
      data-testid="account-correct-modal"
      @update:show="(value: boolean) => (value ? (correctOpen = true) : closeCorrection())"
    >
      <n-space vertical :size="12">
        <n-alert
          v-if="correctError"
          type="error"
          :bordered="false"
          data-testid="account-correct-error"
        >
          {{ correctError }}
        </n-alert>
        <span>
          账号：<b>{{ correctTarget?.name }}</b>
          （当前：{{ environmentLabel(correctTarget?.environment) }}）
        </span>
        <n-alert type="warning" :bordered="false">
          环境创建后不可修改。仅管理员可在账号无任何绑定实例时纠正；有绑定实例会被拒绝。纠正不会迁移持仓/挂单，也不会重启实例。
        </n-alert>
        <n-form-item label="纠正后的环境" :show-feedback="false">
          <n-select
            :value="correctForm.environment"
            :options="correctionOptions"
            data-testid="account-correct-env-select"
            @update:value="onCorrectionEnvironmentChange"
          />
        </n-form-item>
        <n-form-item label="纠正原因（必填）" :show-feedback="false">
          <n-input
            v-model:value="correctForm.reason"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 4 }"
            placeholder="例如：创建时误选仿真，实际为实盘柜台"
            data-testid="account-correct-reason"
          />
        </n-form-item>
      </n-space>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" data-testid="account-correct-cancel" @click="closeCorrection">
            取消
          </n-button>
          <n-button
            size="small"
            type="warning"
            :loading="correcting"
            data-testid="account-correct-submit"
            @click="submitCorrection"
          >
            确认纠正
          </n-button>
        </n-space>
      </template>
    </n-modal>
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
.form-card {
  max-width: 620px;
}
/* P2-17 账号列表行：桌面五列（名称/环境/服务窗口/测试结果/操作）。
   列宽用 minmax(0, …) 允许收缩换行，避免 900/760 出现页面横向滚动。 */
.account-list {
  display: flex;
  flex-direction: column;
  padding: 0 16px;
}
.account-row {
  display: grid;
  grid-template-columns:
    minmax(0, 1.15fr) minmax(0, 1.35fr) minmax(0, 0.75fr) minmax(0, 1.1fr)
    minmax(150px, 210px);
  gap: 10px 18px;
  align-items: start;
  padding: 12px 0;
  border-bottom: 1px solid var(--border);
  min-width: 0;
}
.account-row:last-child {
  border-bottom: none;
}
.cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  min-width: 0;
}
.cell-label {
  font-size: 12px;
  color: var(--text-tertiary);
}
.account-name {
  overflow-wrap: anywhere;
}
.tag-line {
  flex-wrap: wrap;
}
.cell-test .test-msg {
  overflow-wrap: anywhere;
  line-height: 1.5;
}
.cell-actions {
  flex-direction: row;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
@media (max-width: 1100px) {
  .account-row {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
  .cell-actions {
    grid-column: 1 / -1;
  }
}
@media (max-width: 760px) {
  .page-head { align-items: flex-start; flex-direction: column; gap: 8px; }
  .account-list { padding: 0 12px; }
  .account-row { grid-template-columns: minmax(0, 1fr); }
  .cell-actions { grid-column: auto; }
}
.dim {
  color: #888;
  font-size: 12px;
}
.form-hint {
  display: block;
  width: 100%;
  margin-top: 4px;
}
/* 环境 / CTP 服务窗口：控件独占一行，说明与告警在其下方纵向铺满整行。
   n-form-item 内容区默认是 flex 行，直接放 select + hint + alert 会被并排压缩。 */
.field-stack {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 6px;
  width: 100%;
  min-width: 0;
}
.field-stack :deep(.n-select) {
  width: 100%;
}
.field-stack .form-hint,
.field-stack .env-form-alert {
  margin-top: 0;
}
.env-warning {
  font-size: 12px;
}
.env-form-alert {
  width: 100%;
  margin-top: 6px;
}
.delete-confirm {
  max-width: 320px;
  font-size: 13px;
  line-height: 1.6;
}
.delete-confirm ul {
  margin: 6px 0;
  padding-left: 18px;
}
</style>
